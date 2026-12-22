"""What surfacing added on MCP calls and on cache hits (#1811).

A proxied call's ``proxy_metrics`` row stores the length of the text the
surfacing engine added; a cache hit, which writes no row, stores it in the
hit's own ``proxy_cache_daily`` bucket. NULL and an unrecorded hit mean
"unknown", ``0`` means nothing was added.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import mcp.types as mcp_types
import pytest

from helpers import wire_proxy_manager
from memtomem_stm.proxy import metrics as metrics_module
from memtomem_stm.proxy import metrics_store as metrics_store_module
from memtomem_stm.proxy.config import (
    AutoIndexConfig,
    CompressionStrategy,
    ProgressiveConfig,
    ProxyConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.metrics import (
    METADATA_BYPASS_STRATEGY,
    STRUCTURED_BYPASS_STRATEGY,
    CallMetrics,
    TokenTracker,
)
from memtomem_stm.proxy.metrics_store import (
    MetricsStore,
    read_cache_summary,
    read_compression_all_time,
    read_compression_summary,
)
from memtomem_stm.surfacing.surfaced_text import SurfacedText, added_chars

_COL = "surfacing_added_chars"
_CACHE = "proxy_cache_daily"
_MEM = "<surfaced-memories>\n- remembered fact\n</surfaced-memories>"
_BODY = "Plain upstream report body that the cleaner leaves exactly as it is."
_LONG = "\n\n".join(f"Paragraph {i}: distinct upstream text number {i}." for i in range(200))
_DAY = "2026-12-01"


class _Engine:
    """Places ``before``/``after`` around the response, as the real one does."""

    observability = None

    def __init__(self, *, before: str = "", after: str = "", mode: str = "append") -> None:
        self.injection_mode = mode
        self._parts = {"before": before, "after": after}

    async def surface(self, *, response_text: str, **_: Any) -> str:
        return SurfacedText(response_text, **self._parts)


class _FormatterEngine:
    """Renders through the real ``SurfacingFormatter`` and keeps its blocks."""

    observability = None

    def __init__(self, mode: str) -> None:
        from memtomem_stm.surfacing.config import SurfacingConfig
        from memtomem_stm.surfacing.formatter import SurfacingFormatter

        self.injection_mode = mode
        self._formatter = SurfacingFormatter(SurfacingConfig(injection_mode=mode))

    async def surface(self, *, response_text: str, **_: Any) -> str:
        chunk = SimpleNamespace(
            id="mem-1",
            content="remembered fact",
            metadata=SimpleNamespace(source_file=Path("/notes/a.md"), namespace="default"),
        )
        result = SimpleNamespace(chunk=chunk, score=0.9, score_scale=None, score_ceiling=None)
        return self._formatter.inject(response_text, [result], "query")


class _Returns:
    injection_mode = "append"
    observability = None

    def __init__(self, make) -> None:
        self._make = make

    async def surface(self, *, response_text: str, **_: Any) -> str:
        return self._make(response_text)


def _raise(_: str) -> str:
    raise RuntimeError("boom")


@pytest.fixture
def build(tmp_path):
    opened: list[Any] = []

    def _factory(
        *,
        engine: Any = None,
        content: list[Any] | None = None,
        is_error: bool = False,
        index: bool = False,
        **server: Any,
    ):
        cfg = UpstreamServerConfig(
            prefix="test",
            **{"compression": CompressionStrategy.TRUNCATE, "max_result_chars": 50_000, **server},
            max_retries=0,
            reconnect_delay_seconds=0.0,
        )
        kwargs: dict[str, Any] = {}
        index_engine = None
        if index:
            kwargs["auto_index"] = AutoIndexConfig(enabled=True, background=False, min_chars=1)
            index_engine = AsyncMock()
            index_engine.index_file.return_value = SimpleNamespace(
                indexed_chunks=1, skipped_chunks=0
            )
        mgr, store, cache = wire_proxy_manager(
            ProxyConfig(
                config_path=tmp_path / "proxy.json", upstream_servers={"srv": cfg}, **kwargs
            ),
            cfg,
            tmp_path,
            index_engine=index_engine,
            with_cache=True,
        )
        opened.extend((store, cache))
        mgr._surfacing_engine = engine
        blocks = [mcp_types.TextContent(type="text", text=_BODY)] if content is None else content
        mgr._connections["srv"].session.call_tool = AsyncMock(
            return_value=mcp_types.CallToolResult(content=blocks, is_error=is_error)
        )
        return mgr, store

    yield _factory
    for item in opened:
        item.close()


def _text(text: str, **kwargs: Any) -> mcp_types.TextContent:
    return mcp_types.TextContent(type="text", text=text, **kwargs)


def _added(store: MetricsStore) -> list[Any]:
    return [row[0] for row in store._db.execute(f"SELECT {_COL} FROM proxy_metrics ORDER BY id")]


def _buckets(path: Path) -> list[tuple[Any, ...]]:
    """``(day, tool, hits, recorded, adding, added)`` of every cache bucket."""
    db = sqlite3.connect(path)
    try:
        return db.execute(
            "SELECT day, tool, hits, surfacing_recorded_hits, surfacing_adding_hits, "
            f"surfacing_added_chars FROM {_CACHE} ORDER BY day, tool"
        ).fetchall()
    finally:
        db.close()


class TestAddedChars:
    def test_the_joiner_is_not_counted(self):
        assert added_chars(SurfacedText("r", before="ab", after="cde"), "r") == 5

    @pytest.mark.parametrize(
        ("surfaced", "expected"),
        [
            ("r", 0),
            (SurfacedText("r"), 0),
            ("r\n\nmore", None),
            (SurfacedText("x", after="m"), None),
        ],
    )
    def test_zero_and_unknown_are_told_apart(self, surfaced, expected):
        assert added_chars(surfaced, "r") == expected

    def test_a_custom_engines_own_equality_is_not_used(self):
        class _Raises(str):
            def __eq__(self, other):
                raise RuntimeError("eq")

            __hash__ = str.__hash__

        class _Always(str):
            def __eq__(self, other):
                return True

            __hash__ = str.__hash__

        assert added_chars(_Raises("r"), "r") == 0
        assert added_chars(_Raises("r more"), "r") is None
        assert added_chars(_Always("r more"), "r") is None


class TestRow:
    @pytest.fixture(autouse=True)
    def _day(self, monkeypatch):
        """One UTC day, so a run crossing midnight cannot split a bucket."""
        monkeypatch.setattr(metrics_module, "_utc_day", lambda: _DAY)

    @pytest.mark.parametrize("mode", ["append", "prepend"])
    async def test_the_real_formatters_block_cold_and_warm(self, build, mode):
        mgr, store = build(engine=_FormatterEngine(mode))
        delivered = await mgr.call_tool("srv", "t", {"q": 1})
        block = len(delivered) - len(_BODY) - len("\n\n")
        assert block > 100

        await mgr.call_tool("srv", "t", {"q": 1})
        mgr.tracker.flush_cache_counts()

        assert _added(store) == [block], "the hit writes no row"
        [(_, _, *counts)] = _buckets(store._db_path)
        assert counts == [1, 1, 1, block]

    async def test_text_on_both_sides(self, build):
        mgr, store = build(engine=_Engine(before="<pre>", after="<post>"))
        await mgr.call_tool("srv", "t", {})
        assert _added(store) == [11]

    @pytest.mark.parametrize(
        ("mode", "expected"), [("append", len(_MEM)), ("prepend", 0)], ids=["append", "prepend"]
    )
    async def test_legacy_progressive(self, build, mode, expected):
        """``prepend`` is skipped on a progressive first chunk: a known zero."""
        side = "before" if mode == "prepend" else "after"
        mgr, store = build(
            engine=_Engine(**{side: _MEM}, mode=mode),
            content=[_text(_LONG)],
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=2000),
        )
        first = await mgr.call_tool("srv", "t", {})
        assert "stm_proxy_read_more" in first
        assert _added(store) == [expected]

    async def test_one_chunk_progressive_prepend_is_zero_cold_and_the_block_warm(self, build):
        mgr, store = build(
            engine=_Engine(before=_MEM, mode="prepend"),
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=5000),
        )
        await mgr.call_tool("srv", "t", {})
        await mgr.call_tool("srv", "t", {})
        mgr.tracker.flush_cache_counts()
        assert _added(store) == [0]
        assert _buckets(store._db_path)[0][2:] == (1, 1, 1, len(_MEM))

    async def test_a_ratio_guard_fallback_to_progressive(self, build):
        mgr, store = build(
            engine=_Engine(after=_MEM),
            content=[_text("content paragraph. " * 800)],
            max_result_chars=500,
        )
        mgr._apply_compression = AsyncMock(return_value=("x" * 100, None))
        await mgr.call_tool("srv", "t", {})
        [(strategy,)] = store._db.execute("SELECT compression_strategy FROM proxy_metrics")
        assert "→progressive_fallback" in strategy
        assert _added(store) == [len(_MEM)]

    @pytest.mark.parametrize("mode", ["append", "prepend"])
    async def test_structured_delivery(self, build, mode):
        side = "before" if mode == "prepend" else "after"
        mgr, store = build(
            engine=_Engine(**{side: _MEM}, mode=mode),
            content=[_text(_LONG)],
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=1000),
            max_result_chars=1600,
            delivery_format="structured",
        )
        await mgr.call_tool("srv", "t", {})
        assert store._db.execute(
            f"SELECT compression_accounting, {_COL} FROM proxy_metrics"
        ).fetchall() == [("initial_structured_v1", len(_MEM))]
        summary = read_compression_summary(store._db_path)["mcp_surfacing"]
        assert summary["structured"]["added_chars"] == len(_MEM)
        assert summary["recorded_calls"] == 0

    async def test_a_structured_tool_with_plain_output_is_on_the_text_basis(self, build):
        mgr, store = build(
            engine=_Engine(after=_MEM),
            compression=CompressionStrategy.PROGRESSIVE,
            progressive=ProgressiveConfig(chunk_size=5000),
            delivery_format="structured",
        )
        await mgr.call_tool("srv", "t", {})
        assert _added(store) == [len(_MEM)]
        summary = read_compression_summary(store._db_path)["mcp_surfacing"]
        assert (summary["recorded_calls"], summary["structured"]["recorded_calls"]) == (1, 0)

    async def test_the_index_notice_is_not_counted(self, build):
        mgr, store = build(engine=_Engine(after=_MEM), index=True)
        assert "[Indexed]" in str(await mgr.call_tool("srv", "t", {}))
        assert _added(store) == [len(_MEM)]

    @pytest.mark.parametrize(
        ("engine", "server", "expected"),
        [
            (None, {}, 0),
            (_Returns(lambda text: text), {}, 0),
            (_Returns(_raise), {}, 0),
            (_Engine(after=_MEM), {"surfacing_enabled": False}, 0),
            (_Returns(lambda text: f"{text}\n\n{_MEM}"), {}, None),
            (_Returns(lambda _: SurfacedText("other", after=_MEM)), {}, None),
        ],
        ids=["no-engine", "nothing-added", "raises", "off-upstream", "plain-str", "other-text"],
    )
    async def test_zero_is_known_and_null_is_unknown(self, build, engine, server, expected):
        mgr, store = build(engine=engine, **server)
        await mgr.call_tool("srv", "t", {})
        assert _added(store) == [expected]

    async def test_rows_that_run_no_surfacing(self, build):
        """Both bypasses and a result with no text add nothing; an error is
        unknown."""
        image = mcp_types.ImageContent(type="image", data="aGk=", mime_type="image/png")
        metadata = [_text("first", _meta={"audience": "a"}), _text("second")]
        for tool, case in {
            "metadata": {"content": metadata},
            "native": {"content": [_text("x"), image], "delivery_format": "structured"},
            "image": {"content": [image]},
            "empty": {"content": []},
            "error": {"is_error": True},
        }.items():
            mgr, store = build(engine=_Engine(after=_MEM), **case)
            await mgr.call_tool("srv", tool, {})
        rows = store._db.execute(
            f"SELECT tool, compression_strategy, {_COL} FROM proxy_metrics ORDER BY id"
        ).fetchall()
        assert rows == [
            ("metadata", METADATA_BYPASS_STRATEGY, 0),
            ("native", STRUCTURED_BYPASS_STRATEGY, 0),
            ("image", None, 0),
            ("empty", None, 0),
            ("error", None, None),
        ]


class TestHit:
    @pytest.fixture(autouse=True)
    def _day(self, monkeypatch):
        self.day = _DAY
        monkeypatch.setattr(metrics_module, "_utc_day", lambda: self.day)

    async def _suspended_hit(self, build):
        """A hit whose surfacing waits; returns the manager, task and gate."""
        gate, entered = asyncio.Event(), asyncio.Event()

        class _Waits(_Engine):
            async def surface(self, **kwargs: Any) -> str:
                entered.set()
                await gate.wait()
                return await super().surface(**kwargs)

        mgr, store = build(engine=None)
        await mgr.call_tool("srv", "t", {})  # fills the cache; no surfacing
        mgr.tracker.flush_cache_counts()
        mgr._surfacing_engine = _Waits(after=_MEM)
        task = asyncio.create_task(mgr.call_tool("srv", "t", {}))
        await asyncio.wait_for(entered.wait(), 10)
        return mgr, store, task, gate

    async def test_a_hit_cancelled_while_surfacing_counts_and_stays_unrecorded(self, build):
        mgr, store, task, _ = await self._suspended_hit(build)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        mgr.tracker.flush_cache_counts()
        assert _buckets(store._db_path) == [(_DAY, "t", 1, 0, 0, 0)]
        assert read_cache_summary(store._db_path)["surfacing"] == {
            "recorded_hits": 0,
            "unrecorded_hits": 1,
            "adding_hits": 0,
            "added_chars": 0,
        }

    async def test_a_flush_and_a_new_day_while_surfacing_keep_the_hits_bucket(self, build):
        mgr, store, task, gate = await self._suspended_hit(build)
        mgr.tracker.flush_cache_counts()
        assert _buckets(store._db_path) == [(_DAY, "t", 1, 0, 0, 0)]
        self.day = "2026-12-02"
        gate.set()
        await asyncio.wait_for(task, 10)
        mgr.tracker.flush_cache_counts()
        assert _buckets(store._db_path) == [(_DAY, "t", 1, 1, 1, len(_MEM))]

    async def test_a_hit_nothing_was_added_to_is_a_recorded_zero(self, build):
        mgr, store = build(engine=None)
        await mgr.call_tool("srv", "t", {})
        await mgr.call_tool("srv", "t", {})
        mgr.tracker.flush_cache_counts()
        assert _buckets(store._db_path) == [(_DAY, "t", 1, 1, 0, 0)]

    async def test_an_engine_that_does_not_report_leaves_the_hit_unrecorded(self, build):
        mgr, store = build(engine=_Returns(lambda text: f"{text}\n\n{_MEM}"))
        await mgr.call_tool("srv", "t", {})
        await mgr.call_tool("srv", "t", {})
        mgr.tracker.flush_cache_counts()
        assert _buckets(store._db_path) == [(_DAY, "t", 1, 0, 0, 0)]


class TestBuffer:
    @pytest.fixture
    def tracker(self, tmp_path, monkeypatch):
        monkeypatch.setattr(metrics_module, "MAX_CACHE_BUCKETS", 1)
        monkeypatch.setattr(metrics_module, "_utc_day", lambda: _DAY)
        store = MetricsStore(tmp_path / "m.db")
        store.initialize()
        yield TokenTracker(metrics_store=store)
        store.close()

    def _hit(self, tracker, tool):
        return tracker.record_cache_hit(chars=5, server="s", tool=tool)

    def test_a_size_does_not_displace_a_later_cache_event(self, tracker, tmp_path):
        a = self._hit(tracker, "a")
        tracker.flush_cache_counts()
        tracker.record_cache_hit_surfacing(a, 9)  # alone in the only slot
        assert self._hit(tracker, "b") is not None
        tracker.flush_cache_counts()
        assert _buckets(tmp_path / "m.db") == [(_DAY, "a", 1, 0, 0, 0), (_DAY, "b", 1, 0, 0, 0)]

    @pytest.mark.parametrize("event", ["hit", "miss", "unstorable"])
    def test_a_size_is_refused_while_events_fill_the_buffer(self, tracker, tmp_path, event):
        a = self._hit(tracker, "a")
        tracker.flush_cache_counts()
        getattr(tracker, f"record_cache_{event}")(server="s", tool="b")
        tracker.record_cache_hit_surfacing(a, 9)
        assert [key[2] for key in tracker._cache_deltas] == ["b"]
        assert self._hit(tracker, "c") is None, "an event bucket is never dropped for another"
        tracker.flush_cache_counts()
        assert _buckets(tmp_path / "m.db") == [
            (_DAY, "a", 1, 0, 0, 0),
            (_DAY, "b", int(event == "hit"), 0, 0, 0),
        ]

    def test_a_hit_that_was_not_buffered_records_no_size(self):
        tracker = TokenTracker()
        bucket = tracker.record_cache_hit(chars=5, server="s", tool="t")
        assert bucket is None
        tracker.record_cache_hit_surfacing(bucket, 9)
        assert tracker._cache_deltas == {}

    def test_a_failed_flush_keeps_all_seven_counters(self, tracker, tmp_path, monkeypatch):
        bucket = self._hit(tracker, "a")
        tracker.record_cache_miss(server="s", tool="a")
        tracker.record_cache_unstorable(server="s", tool="a")
        tracker.record_cache_hit_surfacing(bucket, 9)
        with monkeypatch.context() as patch:
            patch.setattr(MetricsStore, "_upsert_cache_counts", lambda *_: _raise(""))
            tracker.flush_cache_counts()
        assert _buckets(tmp_path / "m.db") == []
        assert tracker._cache_deltas == {(_DAY, "s", "a"): [1, 5, 1, 1, 1, 1, 9]}
        self._hit(tracker, "a")
        tracker.flush_cache_counts()
        db = sqlite3.connect(tmp_path / "m.db")
        assert db.execute(f"SELECT * FROM {_CACHE}").fetchall() == [
            (_DAY, "s", "a", 2, 10, 1, 1, 1, 1, 9)
        ]
        db.close()

    def test_overlapping_writers_add_all_seven(self, tmp_path):
        path = tmp_path / "many.db"
        setup = MetricsStore(path)
        setup.initialize()
        setup.close()
        barrier = threading.Barrier(4, timeout=10)
        errors: list[BaseException] = []

        def write() -> None:
            store = MetricsStore(path)
            try:
                store.initialize()
                barrier.wait()
                for _ in range(25):
                    store.record_cache_counts({(_DAY, "s", "t"): [2, 3, 4, 5, 2, 1, 7]})
            except BaseException as exc:
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=write) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert errors == []
        db = sqlite3.connect(path)
        assert db.execute(f"SELECT * FROM {_CACHE}").fetchall() == [
            (_DAY, "s", "t", 200, 300, 400, 500, 200, 100, 700)
        ]
        db.close()


def _record(path: Path, rows: list[CallMetrics]) -> None:
    store = MetricsStore(path)
    store.initialize()
    try:
        for row in rows:
            store.record(row)
    finally:
        store.close()


def _row(original: int, compressed: int, added: int | None, **kwargs: Any) -> CallMetrics:
    fields = {"server": "docs", "tool": "search", "compression_accounting": "initial_response_v1"}
    return CallMetrics(
        original_chars=original,
        compressed_chars=compressed,
        surfacing_added_chars=added,
        **{**fields, **kwargs},
    )


_ZERO = {
    "recorded_calls": 0,
    "unrecorded_calls": 0,
    "adding_calls": 0,
    "added_chars": 0,
}


class TestSummary:
    def test_rows_are_told_apart(self, tmp_path):
        path = tmp_path / "m.db"
        structured = {"compression_accounting": "initial_structured_v1"}
        hook = _row(700, 200, 40, source="hook", server="builtin:claude", tool="Bash")
        _record(
            path,
            [
                _row(1000, 400, 100),
                _row(500, 500, 0),
                _row(300, 100, None),
                _row(50, 50, None, is_error=True, compression_accounting=None),
                _row(900, 100, 70, **structured),
                _row(900, 100, 0, **structured),
                _row(900, 100, None, **structured),
                hook,
            ],
        )
        summary = read_compression_summary(path)
        assert summary["mcp_surfacing"] == {
            "recorded_calls": 2,
            "unrecorded_calls": 1,
            "adding_calls": 1,
            "added_chars": 100,
            "saved_chars": 600,
            "net_saved_chars": 500,
            "structured": {
                "recorded_calls": 2,
                "unrecorded_calls": 1,
                "adding_calls": 1,
                "added_chars": 70,
            },
        }
        assert summary["hook_surfacing"] == {
            "recorded_calls": 1,
            "unrecorded_calls": 0,
            "adding_calls": 1,
            "added_chars": 40,
            "saved_chars": 500,
            "net_saved_chars": 460,
        }
        under_hook = read_compression_summary(path, source="hook")
        assert under_hook["mcp_surfacing"] == {
            **_ZERO,
            "saved_chars": 0,
            "net_saved_chars": 0,
            "structured": _ZERO,
        }
        other = read_compression_summary(path, tool="Bash")["mcp_surfacing"]
        assert (other["recorded_calls"], other["unrecorded_calls"]) == (0, 0)

    def test_a_file_without_is_error_still_reads(self, tmp_path):
        path = tmp_path / "m.db"
        db = sqlite3.connect(path)
        db.execute(
            "CREATE TABLE proxy_metrics (id INTEGER PRIMARY KEY, server TEXT, tool TEXT, "
            f"original_chars INTEGER, compressed_chars INTEGER, created_at REAL, source TEXT, {_COL} "
            "INTEGER)"
        )
        db.execute("INSERT INTO proxy_metrics VALUES (1, 's', 't', 10, 4, 1.0, 'mcp', 3)")
        db.commit()
        db.close()
        summary = read_compression_summary(path)
        assert summary["error"] is None
        assert summary["mcp_surfacing"]["net_saved_chars"] == 3

    def test_none_when_not_read(self, tmp_path):
        path = tmp_path / "m.db"
        assert read_compression_summary(path)["mcp_surfacing"] is None
        _record(path, [_row(10, 5, 1)])
        all_time = read_compression_all_time(path)
        assert all_time["available"] is True
        assert all_time["mcp_surfacing"] is None

    def test_a_row_committed_after_the_totals_is_in_neither(self, tmp_path, monkeypatch):
        path = tmp_path / "m.db"
        writer = MetricsStore(path)
        writer.initialize()
        try:
            writer.record(_row(1000, 400, 100))
            real = sqlite3.connect

            def _write(sql: str) -> None:
                if "typeof(original_chars)" in sql:
                    writer.record(_row(5000, 100, 1))

            def _traced(*args: Any, **kwargs: Any):
                db = real(*args, **kwargs)
                db.set_trace_callback(_write)
                return db

            monkeypatch.setattr(sqlite3, "connect", _traced)
            summary = read_compression_summary(path, source="mcp")
            monkeypatch.undo()
            (written,) = writer._db.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone()
        finally:
            writer.close()
        assert written == 2, "positive control: the row did land mid-read"
        assert summary["total_calls"] == 1
        assert summary["mcp_surfacing"]["added_chars"] == 100


def _make_old(path: Path) -> None:
    """The previous release's cache table and stamp, with one bucket in it."""
    store = MetricsStore(path)
    store.initialize()
    store.close()
    db = sqlite3.connect(path)
    db.execute(f"DROP TABLE {_CACHE}")
    db.execute(
        f"CREATE TABLE {_CACHE} (day TEXT NOT NULL, server TEXT NOT NULL, tool TEXT NOT NULL, "
        "hits INTEGER DEFAULT 0, hit_chars INTEGER DEFAULT 0, misses INTEGER DEFAULT 0, "
        "unstorable INTEGER DEFAULT 0, PRIMARY KEY (day, server, tool)) WITHOUT ROWID"
    )
    db.commit()
    db.close()
    _old_release(path)


def _old_release(path: Path) -> None:
    """The previous release opens the file: restamps it and counts 3 hits."""
    db = sqlite3.connect(path)
    db.execute("UPDATE metrics_meta SET value = '2|old' WHERE key = 'schema_fingerprint'")
    db.execute(
        f"INSERT INTO {_CACHE} (day, server, tool, hits, hit_chars, misses, unstorable) "
        f"VALUES ('{_DAY}', 's', 't', 3, 30, 0, 0) ON CONFLICT (day, server, tool) DO UPDATE SET "
        "hits = COALESCE(hits, 0) + excluded.hits, "
        "hit_chars = COALESCE(hit_chars, 0) + excluded.hit_chars"
    )
    db.commit()
    db.close()


def _new_release(path: Path) -> None:
    store = MetricsStore(path)
    store.initialize()
    store.record_cache_counts({(_DAY, "s", "t"): [1, 10, 0, 0, 1, 1, 50]})
    store.close()


def _marker(path: Path) -> str:
    db = sqlite3.connect(path)
    try:
        return db.execute(
            "SELECT value FROM metrics_meta WHERE key = 'cache_rollup_installed_at'"
        ).fetchone()[0]
    finally:
        db.close()


class TestCacheTable:
    def test_an_old_table_reads_its_hits_and_no_sizes(self, tmp_path):
        path = tmp_path / "m.db"
        _make_old(path)
        summary = read_cache_summary(path)
        assert (summary["available"], summary["error"], summary["hits"]) == (True, None, 3)
        assert summary["surfacing"] is None

    def test_old_and_new_releases_take_turns(self, tmp_path):
        path = tmp_path / "m.db"
        _make_old(path)
        marker = _marker(path)
        _new_release(path)
        _old_release(path)
        _new_release(path)
        summary = read_cache_summary(path)
        assert (summary["hits"], summary["hit_chars"]) == (8, 80)
        assert summary["surfacing"] == {
            "recorded_hits": 2,
            "unrecorded_hits": 6,
            "adding_hits": 2,
            "added_chars": 100,
        }
        assert _marker(path) == marker
        db = sqlite3.connect(path)
        (stamp,) = db.execute(
            "SELECT value FROM metrics_meta WHERE key = 'schema_fingerprint'"
        ).fetchone()
        db.close()
        assert stamp == metrics_store_module._SCHEMA_FINGERPRINT

    @pytest.mark.parametrize(
        "damaged",
        [
            (1, 2, 1, 9),  # more recorded hits than hits
            (2, 1, 2, 9),  # more adding hits than recorded ones
            (2, 2, 0, 9),  # characters no hit added
            (2, 2, 2, 1),  # fewer characters than adding hits
            (1, 1, 0, -1),  # cells that are not counts
            (1, 1, 0, None),
            (1, 1, 0, 1.5),
            (1, 1, "x", 0),
        ],
    )
    def test_a_bucket_that_contradicts_itself_counts_as_unrecorded(self, tmp_path, damaged):
        path = tmp_path / "m.db"
        store = MetricsStore(path)
        store.initialize()
        hits, *sizes = damaged
        store.record_cache_counts(
            {
                (_DAY, "s", "bad"): [hits, 5, 1, 0, *sizes],
                (_DAY, "s", "good"): [4, 40, 0, 0, 3, 2, 60],
            }
        )
        store.close()
        summary = read_cache_summary(path)
        assert (summary["hits"], summary["hit_chars"], summary["misses"]) == (hits + 4, 45, 1)
        assert summary["surfacing"] == {
            "recorded_hits": 3,
            "unrecorded_hits": hits + 1,
            "adding_hits": 2,
            "added_chars": 60,
        }
