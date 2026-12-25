"""SQLite persistent metrics store for proxy call history."""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from memtomem_stm.proxy.metrics import (
    CONTEXT_QUERY_AGENT,
    HOOK_COMPRESSION_STATUSES,
    METADATA_BYPASS_STRATEGY,
    STRUCTURED_BYPASS_STRATEGY,
    CacheDeltas,
    CallMetrics,
)
from memtomem_stm.utils.json_out import (
    escape_lone_surrogates,
    has_lone_surrogate,
    require_utf8_identifier,
)
from memtomem_stm.utils.sqlite_private import ensure_private_db_files
from memtomem_stm.utils.redact import exception_summary
from memtomem_stm.utils.sqlite_tuning import tune_connection

logger = logging.getLogger(__name__)

_CREATE = """
CREATE TABLE IF NOT EXISTS proxy_metrics (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    server          TEXT    NOT NULL,
    tool            TEXT    NOT NULL,
    original_chars  INTEGER NOT NULL,
    compressed_chars INTEGER NOT NULL,
    cleaned_chars   INTEGER NOT NULL DEFAULT 0,
    created_at      REAL    NOT NULL
);
"""

_INDEX = "CREATE INDEX IF NOT EXISTS idx_metrics_created ON proxy_metrics(created_at);"

_SOURCE_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_metrics_source_created ON proxy_metrics(source, created_at)"
)

# Backs the predecessor lookup that schedules the per-write trim. The
# (source, created_at) index above cannot serve it: ordering by id inside a
# source degrades to scanning the whole partition there — measured 1.00 ms at
# the 10,000 cap, against 0.0023 ms with this one.
_SOURCE_ID_INDEX = "CREATE INDEX IF NOT EXISTS idx_metrics_source_id ON proxy_metrics(source, id)"

# Index names as they appear in the CREATE statements above, parsed from
# them rather than repeated: the fingerprint has to describe the indexes the
# slow path actually builds, and a hand-copied second list would drift.
_INDEX_NAMES = tuple(
    ddl.split("CREATE INDEX IF NOT EXISTS ", 1)[1].split(maxsplit=1)[0]
    for ddl in (_INDEX, _SOURCE_INDEX, _SOURCE_ID_INDEX)
)

# Columns declared by _CREATE above. Kept beside it so the fingerprint below
# describes the whole schema, base columns included.
_BASE_COLUMNS = frozenset(
    {
        "id",
        "server",
        "tool",
        "original_chars",
        "compressed_chars",
        "cleaned_chars",
        "created_at",
    }
)

# Columns introduced after the initial schema, applied by ``_migrate``.
# Module-level so ``_SCHEMA_FINGERPRINT`` is derived from the same dict the
# migration runs — adding an entry here cannot get out of sync with the
# fingerprint, so there is no version number to forget to bump.
_MIGRATIONS: dict[str, str] = {
    "delivery_format": (
        "ALTER TABLE proxy_metrics ADD COLUMN delivery_format TEXT NOT NULL DEFAULT 'legacy'"
    ),
    "wire_bytes": "ALTER TABLE proxy_metrics ADD COLUMN wire_bytes INTEGER DEFAULT NULL",
    "compression_accounting": (
        "ALTER TABLE proxy_metrics ADD COLUMN compression_accounting TEXT DEFAULT NULL"
    ),
    "is_error": "ALTER TABLE proxy_metrics ADD COLUMN is_error INTEGER NOT NULL DEFAULT 0",
    "error_category": "ALTER TABLE proxy_metrics ADD COLUMN error_category TEXT DEFAULT NULL",
    "error_code": "ALTER TABLE proxy_metrics ADD COLUMN error_code INTEGER DEFAULT NULL",
    "trace_id": "ALTER TABLE proxy_metrics ADD COLUMN trace_id TEXT DEFAULT NULL",
    "compression_strategy": (
        "ALTER TABLE proxy_metrics ADD COLUMN compression_strategy TEXT DEFAULT NULL"
    ),
    # Nullable, deliberately: NOT NULL DEFAULT 0 would backfill every existing
    # row as "not AUTO-selected", which is a claim about calls this column was
    # not there to observe. NULL reads as unknown provenance, which the tuner
    # excludes (#933).
    "strategy_auto_selected": (
        "ALTER TABLE proxy_metrics ADD COLUMN strategy_auto_selected INTEGER DEFAULT NULL"
    ),
    "ratio_violation": (
        "ALTER TABLE proxy_metrics ADD COLUMN ratio_violation INTEGER NOT NULL DEFAULT 0"
    ),
    "scorer_fallback": (
        "ALTER TABLE proxy_metrics ADD COLUMN scorer_fallback INTEGER NOT NULL DEFAULT 0"
    ),
    "index_ok": "ALTER TABLE proxy_metrics ADD COLUMN index_ok INTEGER DEFAULT NULL",
    "index_error": "ALTER TABLE proxy_metrics ADD COLUMN index_error TEXT DEFAULT NULL",
    "chunks_indexed": (
        "ALTER TABLE proxy_metrics ADD COLUMN chunks_indexed INTEGER NOT NULL DEFAULT 0"
    ),
    "extract_ok": "ALTER TABLE proxy_metrics ADD COLUMN extract_ok INTEGER DEFAULT NULL",
    "extract_error": "ALTER TABLE proxy_metrics ADD COLUMN extract_error TEXT DEFAULT NULL",
    "surfacing_on_progressive_ok": (
        "ALTER TABLE proxy_metrics ADD COLUMN surfacing_on_progressive_ok INTEGER DEFAULT NULL"
    ),
    "surface_error": "ALTER TABLE proxy_metrics ADD COLUMN surface_error TEXT DEFAULT NULL",
    "error_message": "ALTER TABLE proxy_metrics ADD COLUMN error_message TEXT DEFAULT NULL",
    # Provenance: pre-existing rows are all proxied MCP calls, so the
    # backfill default is ``'mcp'``; ``mms hook`` writes ``'hook'`` for
    # native built-in tools. NOT NULL + DEFAULT keeps old rows readable.
    "source": "ALTER TABLE proxy_metrics ADD COLUMN source TEXT NOT NULL DEFAULT 'mcp'",
    # ``mms hook`` rows only (``CallMetrics.hook_compression_status``). NULL on
    # MCP rows and on hook rows written before the column, which readers report
    # as "not recorded" rather than guess.
    "hook_compression_status": (
        "ALTER TABLE proxy_metrics ADD COLUMN hook_compression_status TEXT DEFAULT NULL"
    ),
    # ``CallMetrics.context_query_source``. Nullable for the reason
    # ``strategy_auto_selected`` is: a default of ``'none'`` would claim that
    # calls recorded before the column carried no query.
    "context_query_source": (
        "ALTER TABLE proxy_metrics ADD COLUMN context_query_source TEXT DEFAULT NULL"
    ),
    # ``CallMetrics.surfacing_added_chars``; written on hook rows and on
    # successful MCP rows. NULL means not recorded (error rows, an engine
    # result that does not report its parts, and rows from writers without the
    # value), never zero.
    "surfacing_added_chars": (
        "ALTER TABLE proxy_metrics ADD COLUMN surfacing_added_chars INTEGER DEFAULT NULL"
    ),
}

# Schema bookkeeping in a table of our own rather than in ``PRAGMA
# user_version``. That pragma is a property of the DATABASE, not of a table,
# and ``metrics.db_path`` takes an arbitrary path — point it at a file another
# component stamps (the response cache does) and this store would read a number
# it never wrote, so the migration below would silently not run (#797). Nothing
# stops another component from touching a named table, but no other component in
# this codebase writes this one, whereas ``user_version`` is a single slot they
# all inevitably share.
_META_CREATE = """
CREATE TABLE IF NOT EXISTS metrics_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_SCHEMA_FINGERPRINT_KEY = "schema_fingerprint"

# Version of the fingerprint's own ENCODING, not of the schema. Bump it when the
# string below changes shape — a new field, a different separator — so stamps
# written by an older layout cannot accidentally compare equal to a new one.
#
# Additive schema changes need no bump: a new column changes ``_MIGRATIONS`` and
# a new index changes ``_INDEX_NAMES``, and both feed the fingerprint directly.
# A bump is also NOT a way to apply a *non*-additive change (an existing
# column's type or default, a dropped index): the slow path only ever adds
# (``IF NOT EXISTS`` DDL, ``_migrate`` skips columns that exist by name), so it
# would stamp "current" over a schema it never changed. Those need a real
# migration step first — a pre-existing limit of this store, not one the
# fingerprint introduces.
_SCHEMA_EPOCH = 3

# ── Daily rollup (#1316) ────────────────────────────────────────────────────
#
# Per-source trims remove rows from ``proxy_metrics``, so "all time" has
# to live somewhere trimming never reaches. ``proxy_metrics_daily`` holds the
# rows that have LEFT the raw table: an AFTER DELETE trigger folds each deleted
# row into its ``(UTC day, source, server, tool)`` bucket, and an all-time
# total is the daily buckets plus the rows still retained. Rolling up on delete
# rather than on insert is what makes this exact:
#
# - each row is either still retained or was deleted exactly once, and the
#   trigger runs inside the deleting statement, so there is no watermark, no
#   backfill and nothing to double count;
# - the trigger lives in the database file, so a DELETE issued by an older STM
#   build — which knows nothing about this table — still feeds it. Mixed
#   versions writing one file are the normal state (each MCP client spawns its
#   own proxy), and an insert-side counter would miss every row they write.
#
# Contract: ANY delete from ``proxy_metrics`` is rolled up, so to reset the
# history clear both tables with ``DELETE FROM``, ``proxy_metrics`` FIRST — the
# other order refills the daily table from the rows being deleted. Never ``DROP TABLE
# proxy_metrics_daily`` while the trigger exists: the trigger would then fail
# with "no such table", which fails every trim on every binary — rolling back
# the write that triggered it, and the next write retries that trim (its
# rolled-back id is reused), so nearly every write fails — and fails startup
# reconciliation too.
#
# The trigger must therefore be unable to fail. Its UPSERT can fail only on a
# NOT NULL violation, a type error, a missing table, or I/O. The table is not
# STRICT (no type errors), the missing table is the contract above, and I/O
# would fail the DELETE anyway. That leaves NOT NULL. The counters are
# nullable, so no inserted value or increment can violate it even if a future
# term forgets its guard (integer overflow in ``+`` turns REAL rather than
# raising); in practice the ``_finite`` guard below already keeps every
# contribution a number. Only the key
# columns are NOT NULL, and each has a non-NULL fallback: ``date()`` returns
# NULL for a ``created_at`` it cannot convert (text, 1e300), so such rows land
# in the ``'unknown'`` day.
#
# Values are kept finite at the source rather than repaired downstream: each
# summed column passes through ``_finite`` (see ``_row_terms``), so a NULL,
# text, ``inf`` or NaN contributes 0 and no bucket can hold a non-finite
# counter — which would otherwise poison every later increment (``inf + -inf``
# is NULL) and break rendering. The increments also start from
# ``COALESCE(counter, 0)``, so a counter blanked by outside damage recovers.
#
# Changing the trigger body later needs a new trigger name (the ``_v1``
# suffix) plus a DROP of the old one: ``CREATE TRIGGER IF NOT EXISTS`` keeps an
# existing trigger as it is. The installer also compares the trigger's stored
# SQL with this version's (below), so a changed body under the same name would
# read as damage on every DB.
#
# Three markers in ``metrics_meta`` describe coverage (#1527): when the rollup
# was installed, how many rows had already been trimmed then (``'unknown'``
# when that cannot be established), and from when the history is known
# complete. The rollup is whole only when the daily table, the trigger exactly
# as this version creates it, and valid, consistent markers are all there; a
# DB installed before the third marker existed lacks it and is complete from
# its installation. When the file shows any trace of an earlier installation
# but the rollup is not whole, something outside STM removed or changed part
# of it, and rows may have been trimmed unrolled at any time: the next
# stale-stamp open rebuilds it, records the loss as unknown and moves the
# "complete from" boundary to then, rather than trying to tell the damage
# cases apart. This is the rule of ``progressive_reads_store`` (#1328).

_DAILY_TABLE = "proxy_metrics_daily"
_ROLLUP_TRIGGER = "proxy_metrics_rollup_on_delete_v1"
_ROLLUP_INSTALLED_KEY = "rollup_installed_at"
_ROLLUP_LOST_KEY = "rollup_rows_lost_before_install"
_ROLLUP_COMPLETE_FROM_KEY = "rollup_complete_from"
_ROLLUP_MARKER_KEYS = (_ROLLUP_INSTALLED_KEY, _ROLLUP_LOST_KEY, _ROLLUP_COMPLETE_FROM_KEY)
# Stored when the loss cannot be established: not an int, so the reader
# reports it as an unknown count.
_ROLLUP_LOST_UNKNOWN = "unknown"
_UNKNOWN_DAY = "unknown"

# What one row contributes to its bucket. These are also the daily table's
# counter columns, and the per-row terms ``read_compression_summary`` sums, so
# the live summary and the rollup apply one rule.
_ROLLUP_COUNTERS = (
    "calls",
    "errors",
    "legacy_calls",
    "legacy_original_chars",
    "legacy_compressed_chars",
    "classified_calls",
    "unclassified_calls",
    "structured_calls",
    "structured_original_chars",
    "structured_base_chars",
    "structured_wire_bytes",
)


def _finite(expr: str) -> str:
    """``expr`` when it is a number in int64 range, else 0.

    A comparison, not ``abs()``: ``abs(-9223372036854775808)`` raises "integer
    overflow", and nothing in the trigger may raise. NULL and NaN (stored as
    NULL) fail ``BETWEEN``; text compares above every number; ``inf`` is out of
    range — all contribute 0.
    """
    return f"CASE WHEN {expr} BETWEEN -9.2e18 AND 9.2e18 THEN {expr} ELSE 0 END"


def _finite_total(expr: str) -> str:
    """``expr`` when it is any finite number, else 0 — the guard for a bucket.

    Not ``_finite``: a daily counter is a SUM of guarded rows, and two in-range
    rows can legitimately add past int64, where the trigger's ``+`` turns REAL
    rather than raising. Zeroing that bucket would make all-time totals drop
    the moment retention trims the rows. NULL, text (it compares above every
    number) and ``±inf`` still contribute 0.
    """
    return (
        f"CASE WHEN {expr} BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308 "
        f"THEN {expr} ELSE 0 END"
    )


def _count(value: Any) -> Any:
    """An aggregate as the ``int`` it is, unless it is fractional.

    A float arrives from the ``TOTAL`` fallback in ``_read_compression``, or
    from ``SUM`` over a daily counter the trigger turned REAL past int64. An
    integral one goes back to ``int`` so the output keeps its type; a
    fractional one (only an outside write stores a fractional size) stays as
    ``SUM`` returns it.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value or 0


def _finite_float(value: object) -> float | None:
    """A marker timestamp, or None unless it is a finite number."""
    if not isinstance(value, str | int | float):
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def _lost_count(value: object) -> int | None:
    """The recorded pre-install loss, or None when unknown or unreadable."""
    # ``isdigit`` alone accepts digits ``int()`` rejects, such as ``'²'``, and
    # the length cap keeps ``int()`` below Python's digit limit: a row count
    # never needs more than an int64's 19 digits.
    if not isinstance(value, str) or not (len(value) <= 19 and value.isascii() and value.isdigit()):
        return None
    return int(value)


def _decoded(value: object) -> object:
    """A marker read as bytes, as text — or None when it is not valid UTF-8."""
    if not isinstance(value, bytes):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _structured_predicate(cols: Collection[str], prefix: str = "") -> str:
    """SQL that is true for a row accounted as a structured delivery.

    Every other row is a legacy text row: the rows whose sizes make up
    ``saved_chars``. Shared by :func:`_row_terms` and the surfacing-size read
    in :func:`_read_compression`, so the two cannot disagree on which rows
    those are.
    """
    if "compression_accounting" not in cols:
        return "0"
    return f"COALESCE({prefix}compression_accounting = 'initial_structured_v1', 0)"


def _row_terms(cols: Collection[str], prefix: str = "") -> dict[str, str]:
    """SQL for what one ``proxy_metrics`` row contributes to each counter.

    ``prefix`` is ``""`` for an aggregate over the table and ``"OLD."`` inside
    the delete trigger. ``cols`` is the set of columns the table has: each term
    reads a column only when it exists, so a pre-migration DB still reads (the
    trigger is created after ``_migrate`` and always gets the full set).

    Old progressive writers used incompatible bases (#1039). Their values stay
    in the totals, but rows of unknown basis are counted rather than
    relabelled. "Unclassified" is limited to what can distort a saved ratio: a
    successful MCP row that contributes size. Error and no-payload rows written
    by current code carry no stamp and no basis. A pre-``is_error`` DB cannot
    tell errors apart, so its sized rows all count.

    Every summed value goes through ``_finite``: NULL, text, ``inf`` and NaN
    contribute 0, so neither the rollup nor a live total can turn non-finite
    or NULL (see the rollup notes above). No writer produces such values —
    sizes come from ``len()`` — so this changes nothing for real rows.
    """
    p = prefix
    accounting = "compression_accounting" in cols
    structured = _structured_predicate(cols, p)
    legacy = f"NOT ({structured})"
    known = f"COALESCE({p}compression_accounting = 'initial_response_v1', 0)" if accounting else "0"
    mcp = f"{p}source = 'mcp'" if "source" in cols else "1"
    success = f"{p}is_error = 0" if "is_error" in cols else "1"
    sized = f"({p}original_chars > 0 OR {p}compressed_chars > 0)"
    original = _finite(f"{p}original_chars")
    compressed = _finite(f"{p}compressed_chars")
    wire = _finite(f"{p}wire_bytes") if "wire_bytes" in cols else "0"

    def when(condition: str, value: str) -> str:
        return f"CASE WHEN {condition} THEN {value} ELSE 0 END"

    return {
        "calls": "1",
        "errors": _finite(f"{p}is_error") if "is_error" in cols else "0",
        "legacy_calls": when(legacy, "1"),
        "legacy_original_chars": when(legacy, original),
        "legacy_compressed_chars": when(legacy, compressed),
        "classified_calls": when(f"{mcp} AND {known}", "1"),
        "unclassified_calls": when(
            f"{mcp} AND {legacy} AND NOT {known} AND {success} AND {sized}", "1"
        ),
        "structured_calls": when(structured, "1"),
        "structured_original_chars": when(structured, original),
        "structured_base_chars": when(structured, compressed),
        "structured_wire_bytes": when(structured, wire),
    }


def _created_at_terms(prefix: str = "") -> tuple[str, str]:
    """``(day, epoch-or-NULL)`` for a row's ``created_at``.

    A value ``date()`` cannot convert maps to the ``'unknown'`` day and a NULL
    timestamp, never to NULL day (the trigger's NOT NULL key).
    """
    converted = f"date({prefix}created_at, 'unixepoch')"
    day = f"COALESCE({converted}, '{_UNKNOWN_DAY}')"
    epoch = f"CASE WHEN {converted} IS NULL THEN NULL ELSE CAST({prefix}created_at AS REAL) END"
    return day, epoch


_DAILY_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {_DAILY_TABLE} (\n"
    "    day TEXT NOT NULL,\n"
    "    source TEXT NOT NULL,\n"
    "    server TEXT NOT NULL,\n"
    "    tool TEXT NOT NULL,\n"
    # Nullable on purpose — see the rollup notes above.
    + "".join(f"    {name} INTEGER DEFAULT 0,\n" for name in _ROLLUP_COUNTERS)
    + "    min_created_at REAL,\n"
    "    PRIMARY KEY (day, source, server, tool)\n"
    ") WITHOUT ROWID"
)


def _rollup_trigger_ddl() -> str:
    terms = _row_terms(_BASE_COLUMNS | set(_MIGRATIONS), prefix="OLD.")
    day, epoch = _created_at_terms("OLD.")
    columns = ", ".join(("day", "source", "server", "tool", *_ROLLUP_COUNTERS, "min_created_at"))
    values = ", ".join(
        (
            day,
            "COALESCE(OLD.source, '')",
            "COALESCE(OLD.server, '')",
            "COALESCE(OLD.tool, '')",
            *(terms[name] for name in _ROLLUP_COUNTERS),
            epoch,
        )
    )
    increments = ", ".join(
        f"{name} = COALESCE({name}, 0) + excluded.{name}" for name in _ROLLUP_COUNTERS
    )
    # Scalar ``min(x, NULL)`` is NULL in SQLite, so a NULL on either side keeps
    # the other rather than erasing a known timestamp.
    earliest = (
        "min_created_at = CASE WHEN excluded.min_created_at IS NULL THEN min_created_at "
        "WHEN min_created_at IS NULL THEN excluded.min_created_at "
        "ELSE min(min_created_at, excluded.min_created_at) END"
    )
    return (
        f"CREATE TRIGGER IF NOT EXISTS {_ROLLUP_TRIGGER} "
        "AFTER DELETE ON proxy_metrics FOR EACH ROW BEGIN "
        f"INSERT INTO {_DAILY_TABLE} ({columns}) VALUES ({values}) "
        "ON CONFLICT (day, source, server, tool) DO UPDATE SET "
        f"{increments}, {earliest}; END"
    )


_ROLLUP_TRIGGER_DDL = _rollup_trigger_ddl()
# What SQLite keeps in ``sqlite_master.sql`` for it: the statement as written,
# minus ``IF NOT EXISTS``. Renaming either table rewrites that text.
_ROLLUP_TRIGGER_STORED_SQL = _ROLLUP_TRIGGER_DDL.replace(
    "CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1
)

# ── Hook status rollup (#1442) ──────────────────────────────────────────────
#
# ``proxy_metrics_daily`` keeps no ``hook_compression_status``, so once a hook
# row is trimmed its status would be gone while its call still counts toward
# the all-time totals. A second, separately named table and trigger keep the
# status of every trimmed ``source='hook'`` row, per ``(UTC day, server, tool,
# kind, status)``. They sit beside the daily rollup rather than changing it:
# a new ``_v1`` body would need a new trigger name, and an older binary
# re-running its slow path recreates the old one beside it, counting each
# delete twice. Everything the rollup notes above say applies here too —
# rolled up on delete, so exact and fed by older binaries' deletes; ANY delete
# from ``proxy_metrics`` is rolled up; the trigger must be unable to fail, so
# the counters are nullable, every key has a non-NULL fallback, and sizes pass
# through ``_finite``; and never ``DROP`` the table while its trigger exists.
#
# ``kind`` separates three things without a sentinel string (``''`` is a value
# a writer can store, which the reader reports as ``other``):
#
# - ``_STATUS_KIND_VALUE``: a stored status, kept verbatim in ``status``.
#   Folding unknown names into ``other`` happens on read, not here: the
#   trigger body is fixed once installed, so folding here would turn a status
#   name a later version adds into ``other`` for good.
# - ``_STATUS_KIND_NULL``: a row that recorded no status (written before the
#   column existed, or by an older writer); ``status`` is ``''``.
# - ``_STATUS_KIND_NOT_KEPT``: hook calls already in ``proxy_metrics_daily``
#   when this table was created, whose status was not kept anywhere;
#   ``status`` is ``''``. Seeded once, in the transaction that creates the
#   table, so the status counts add up to the hook calls of the daily rollup.
#   If the table is ever recreated after a ``DROP``, the reseed also covers
#   calls whose status this table had held — hence "not kept", not "before
#   installation".
#
# The source match is ``COLLATE BINARY`` so the trigger takes exactly the rows
# that ``proxy_metrics_daily`` files under ``'hook'`` (its key columns are
# BINARY), whatever collation an outside schema gave ``source``.
#
# The status buckets are subordinate to the daily ones: a third trigger,
# ``AFTER DELETE ON proxy_metrics_daily``, removes the status rows of a deleted
# hook bucket. That keeps the reset documented before this table existed
# (``DELETE FROM proxy_metrics``, then ``DELETE FROM proxy_metrics_daily``)
# complete — without it, a reset by those instructions would leave status
# counts for calls the totals no longer have. Nothing in STM deletes from the
# daily table (the rollup trigger only upserts, which fires no delete
# trigger), so this runs on manual resets only; it can fail only when the
# status table is gone, which is the ``DROP`` hazard above.

_STATUS_DAILY_TABLE = "proxy_metrics_hook_status_daily"
_STATUS_ROLLUP_TRIGGER = "proxy_metrics_hook_status_rollup_on_delete_v1"
_STATUS_RESET_TRIGGER = "proxy_metrics_hook_status_follow_daily_delete_v1"
_STATUS_COLUMN = "hook_compression_status"
_STATUS_KIND_VALUE = 0
_STATUS_KIND_NULL = 1
_STATUS_KIND_NOT_KEPT = 2

_STATUS_DAILY_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {_STATUS_DAILY_TABLE} (\n"
    "    day TEXT NOT NULL,\n"
    "    server TEXT NOT NULL,\n"
    "    tool TEXT NOT NULL,\n"
    "    kind INTEGER NOT NULL,\n"
    "    status TEXT NOT NULL,\n"
    # Nullable on purpose — see the rollup notes above.
    "    calls INTEGER DEFAULT 0,\n"
    "    original_chars INTEGER DEFAULT 0,\n"
    "    PRIMARY KEY (day, server, tool, kind, status)\n"
    ") WITHOUT ROWID"
)


def _status_rollup_trigger_ddl() -> str:
    day, _epoch = _created_at_terms("OLD.")
    status = f"OLD.{_STATUS_COLUMN}"
    kind = f"CASE WHEN {status} IS NULL THEN {_STATUS_KIND_NULL} ELSE {_STATUS_KIND_VALUE} END"
    values = ", ".join(
        (
            day,
            "COALESCE(OLD.server, '')",
            "COALESCE(OLD.tool, '')",
            kind,
            f"COALESCE({status}, '')",
            "1",
            _finite("OLD.original_chars"),
        )
    )
    return (
        f"CREATE TRIGGER IF NOT EXISTS {_STATUS_ROLLUP_TRIGGER} "
        "AFTER DELETE ON proxy_metrics FOR EACH ROW "
        "WHEN OLD.source = 'hook' COLLATE BINARY BEGIN "
        f"INSERT INTO {_STATUS_DAILY_TABLE} "
        "(day, server, tool, kind, status, calls, original_chars) "
        f"VALUES ({values}) "
        "ON CONFLICT (day, server, tool, kind, status) DO UPDATE SET "
        "calls = COALESCE(calls, 0) + excluded.calls, "
        "original_chars = COALESCE(original_chars, 0) + excluded.original_chars; END"
    )


_STATUS_ROLLUP_TRIGGER_DDL = _status_rollup_trigger_ddl()

_STATUS_RESET_TRIGGER_DDL = (
    f"CREATE TRIGGER IF NOT EXISTS {_STATUS_RESET_TRIGGER} "
    f"AFTER DELETE ON {_DAILY_TABLE} FOR EACH ROW "
    "WHEN OLD.source = 'hook' COLLATE BINARY BEGIN "
    f"DELETE FROM {_STATUS_DAILY_TABLE} "
    "WHERE day = OLD.day AND server = OLD.server AND tool = OLD.tool; END"
)

# The columns ``_read_hook_status`` reads from the status table.
_STATUS_READ_COLUMNS = frozenset(
    ("day", "server", "tool", "kind", "status", "calls", "original_chars")
)

# What ``sqlite_master.sql`` holds for each status trigger, as for
# ``_ROLLUP_TRIGGER_STORED_SQL``: renaming a table they name rewrites it.
_STATUS_TRIGGER_STORED_SQL = {
    name: ddl.replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1)
    for name, ddl in (
        (_STATUS_ROLLUP_TRIGGER, _STATUS_ROLLUP_TRIGGER_DDL),
        (_STATUS_RESET_TRIGGER, _STATUS_RESET_TRIGGER_DDL),
    )
}

# One copy per daily row: ``proxy_metrics_daily`` has exactly one row per
# ``(day, 'hook', server, tool)``, so nothing is aggregated and nothing can
# overflow into an error that would fail the installation. The ``WHERE`` also
# keeps ``INSERT ... SELECT ... ON CONFLICT`` unambiguous to the parser.
_STATUS_SEED = (
    f"INSERT INTO {_STATUS_DAILY_TABLE} "
    "(day, server, tool, kind, status, calls, original_chars) "
    f"SELECT day, server, tool, {_STATUS_KIND_NOT_KEPT}, '', {_finite_total('calls')}, "
    f"{_finite_total('legacy_original_chars')} + {_finite_total('structured_original_chars')} "
    f"FROM {_DAILY_TABLE} WHERE source = 'hook' COLLATE BINARY "
    "ON CONFLICT (day, server, tool, kind, status) DO NOTHING"
)

# ── Hook surfacing rollup (#1812) ───────────────────────────────────────────
#
# ``proxy_metrics_daily`` does not keep ``surfacing_added_chars`` either, so a
# third table and trigger keep what surfacing added on the trimmed hook rows
# that recorded it, per ``(UTC day, server, tool)``. Beside the daily rollup
# rather than in it for the reasons given for the hook status, and under the
# same contract: rolled up on delete, unable to fail, never ``DROP`` the table
# while its trigger exists, cleared with the daily buckets by a trigger of its
# own.
#
# Only *recorded* rows reach it, by the rule ``_read_added_by_surfacing``
# applies to retained ones (``_recorded_terms``). The unrecorded calls are not
# stored: they are the daily hook bucket's ``legacy_calls`` minus
# ``recorded_calls``. So calls the daily rollup counted before this table existed
# are unrecorded with nothing to seed, and so is a call this trigger missed.
#
# The price is a weaker check than the status rollup's, which counts every
# call: a missed trim leaves no deficit to see, and rows that outlived a reset
# (its trigger was missing) are credited to later calls of the same bucket once
# enough of them are trimmed. Both take a change from outside STM.
_SURFACING_DAILY_TABLE = "proxy_metrics_hook_surfacing_daily"
_SURFACING_ROLLUP_TRIGGER = "proxy_metrics_hook_surfacing_rollup_on_delete_v1"
_SURFACING_RESET_TRIGGER = "proxy_metrics_hook_surfacing_follow_daily_delete_v1"
_SURFACING_COLUMN = "surfacing_added_chars"
_SURFACING_COUNTERS = ("recorded_calls", "adding_calls", "added_chars", "saved_chars")

_SURFACING_DAILY_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {_SURFACING_DAILY_TABLE} (\n"
    "    day TEXT NOT NULL,\n"
    "    server TEXT NOT NULL,\n"
    "    tool TEXT NOT NULL,\n"
    # Nullable on purpose — see the rollup notes above.
    + "".join(f"    {name} INTEGER DEFAULT 0,\n" for name in _SURFACING_COUNTERS)
    + "    PRIMARY KEY (day, server, tool)\n"
    ") WITHOUT ROWID"
)


def _stored_integer(column: str, value: str | None = None) -> str:
    """SQL for ``value`` (default: the column) when ``column`` holds an integer, else NULL."""
    return f"CASE WHEN typeof({column}) = 'integer' THEN {value or column} END"


def _recorded_terms(prefix: str = "") -> tuple[str, str, str]:
    """``(original, compressed, added)`` of a row, each NULL when unusable.

    A text row *recorded* what surfacing added when none of the three is NULL.
    Shared by the retained read and the delete trigger, so a trimmed row counts
    as it did while it was retained.
    """
    original, compressed, added = (
        f"{prefix}original_chars",
        f"{prefix}compressed_chars",
        f"{prefix}{_SURFACING_COLUMN}",
    )
    return (
        _stored_integer(original, _finite(original)),
        _stored_integer(compressed, _finite(compressed)),
        _stored_integer(added, f"CASE WHEN {added} >= 0 THEN {added} END"),
    )


def _surfacing_rollup_trigger_ddl() -> str:
    day, _epoch = _created_at_terms("OLD.")
    structured = _structured_predicate(_BASE_COLUMNS | set(_MIGRATIONS), "OLD.")
    original, compressed, added = _recorded_terms("OLD.")
    values = ", ".join(
        (
            day,
            "COALESCE(OLD.server, '')",
            "COALESCE(OLD.tool, '')",
            "1",
            f"({added}) > 0",
            added,
            f"({original}) - ({compressed})",
        )
    )
    increments = ", ".join(
        f"{name} = COALESCE({name}, 0) + excluded.{name}" for name in _SURFACING_COUNTERS
    )
    return (
        f"CREATE TRIGGER IF NOT EXISTS {_SURFACING_ROLLUP_TRIGGER} "
        "AFTER DELETE ON proxy_metrics FOR EACH ROW "
        f"WHEN OLD.source = 'hook' COLLATE BINARY AND NOT ({structured}) "
        f"AND ({original}) IS NOT NULL AND ({compressed}) IS NOT NULL "
        f"AND ({added}) IS NOT NULL BEGIN "
        f"INSERT INTO {_SURFACING_DAILY_TABLE} "
        f"(day, server, tool, {', '.join(_SURFACING_COUNTERS)}) VALUES ({values}) "
        f"ON CONFLICT (day, server, tool) DO UPDATE SET {increments}; END"
    )


_SURFACING_ROLLUP_TRIGGER_DDL = _surfacing_rollup_trigger_ddl()

_SURFACING_RESET_TRIGGER_DDL = (
    f"CREATE TRIGGER IF NOT EXISTS {_SURFACING_RESET_TRIGGER} "
    f"AFTER DELETE ON {_DAILY_TABLE} FOR EACH ROW "
    "WHEN OLD.source = 'hook' COLLATE BINARY BEGIN "
    f"DELETE FROM {_SURFACING_DAILY_TABLE} "
    "WHERE day = OLD.day AND server = OLD.server AND tool = OLD.tool; END"
)

_SURFACING_TRIGGER_STORED_SQL = {
    name: ddl.replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1)
    for name, ddl in (
        (_SURFACING_ROLLUP_TRIGGER, _SURFACING_ROLLUP_TRIGGER_DDL),
        (_SURFACING_RESET_TRIGGER, _SURFACING_RESET_TRIGGER_DDL),
    )
}

# ── MCP surfacing rollup (#1821) ────────────────────────────────────────────
#
# What surfacing added on the trimmed MCP rows, per ``(UTC day, server, tool,
# kind)``, under the same contract as the two rollups above. The hook table's
# subtraction does not work here: the MCP figure leaves errors out and counts
# structured deliveries apart, while the daily ``errors`` sums both. So this
# table counts *every* trimmed ``source='mcp'`` row under a kind, and the calls
# of a bucket add up to those of its daily bucket, which the reader checks.
#
# - ``_MCP_KIND_TEXT`` and ``_MCP_KIND_STRUCTURED``: successful rows. Which of
#   them are recorded follows ``_read_added_by_surfacing``: a structured row by
#   its added value alone, a text row by its sizes too. Only text rows have a
#   saving.
# - ``_MCP_KIND_EXCLUDED``: rows that are not ``is_error = 0``; only counted.
# - ``_MCP_KIND_NOT_KEPT``: successful calls already in the daily rollup when
#   the table was created, text or structured; only counted. Seeded once, like
#   the hook status, with the daily ``errors`` seeded as excluded.
_MCP_SURFACING_DAILY_TABLE = "proxy_metrics_mcp_surfacing_daily"
_MCP_SURFACING_ROLLUP_TRIGGER = "proxy_metrics_mcp_surfacing_rollup_on_delete_v1"
_MCP_SURFACING_RESET_TRIGGER = "proxy_metrics_mcp_surfacing_follow_daily_delete_v1"
_MCP_KIND_TEXT = 0
_MCP_KIND_STRUCTURED = 1
_MCP_KIND_EXCLUDED = 2
_MCP_KIND_NOT_KEPT = 3
_MCP_SURFACING_COUNTERS = ("calls", *_SURFACING_COUNTERS)

_MCP_SURFACING_DAILY_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {_MCP_SURFACING_DAILY_TABLE} (\n"
    "    day TEXT NOT NULL,\n"
    "    server TEXT NOT NULL,\n"
    "    tool TEXT NOT NULL,\n"
    "    kind INTEGER NOT NULL,\n"
    # Nullable on purpose — see the rollup notes above.
    + "".join(f"    {name} INTEGER DEFAULT 0,\n" for name in _MCP_SURFACING_COUNTERS)
    + "    PRIMARY KEY (day, server, tool, kind)\n"
    ") WITHOUT ROWID"
)


def _mcp_surfacing_rollup_trigger_ddl() -> str:
    day, _epoch = _created_at_terms("OLD.")
    structured = _structured_predicate(_BASE_COLUMNS | set(_MIGRATIONS), "OLD.")
    original, compressed, added = _recorded_terms("OLD.")
    # Positive test first: a NULL ``is_error`` is excluded, as the retained
    # read's ``is_error = 0`` leaves it out.
    kind = (
        f"CASE WHEN OLD.is_error = 0 THEN CASE WHEN {structured} THEN {_MCP_KIND_STRUCTURED} "
        f"ELSE {_MCP_KIND_TEXT} END ELSE {_MCP_KIND_EXCLUDED} END"
    )
    sized = f"({original}) IS NOT NULL AND ({compressed}) IS NOT NULL"
    recorded = f"OLD.is_error = 0 AND ({added}) IS NOT NULL AND ({structured} OR ({sized}))"

    def when(condition: str, value: str) -> str:
        return f"CASE WHEN {condition} THEN {value} ELSE 0 END"

    values = ", ".join(
        (
            day,
            "COALESCE(OLD.server, '')",
            "COALESCE(OLD.tool, '')",
            kind,
            "1",
            when(recorded, "1"),
            when(recorded, f"({added}) > 0"),
            when(recorded, f"({added})"),
            when(f"{recorded} AND NOT ({structured})", f"({original}) - ({compressed})"),
        )
    )
    increments = ", ".join(
        f"{name} = COALESCE({name}, 0) + excluded.{name}" for name in _MCP_SURFACING_COUNTERS
    )
    return (
        f"CREATE TRIGGER IF NOT EXISTS {_MCP_SURFACING_ROLLUP_TRIGGER} "
        "AFTER DELETE ON proxy_metrics FOR EACH ROW "
        "WHEN OLD.source = 'mcp' COLLATE BINARY BEGIN "
        f"INSERT INTO {_MCP_SURFACING_DAILY_TABLE} "
        f"(day, server, tool, kind, {', '.join(_MCP_SURFACING_COUNTERS)}) VALUES ({values}) "
        f"ON CONFLICT (day, server, tool, kind) DO UPDATE SET {increments}; END"
    )


_MCP_SURFACING_ROLLUP_TRIGGER_DDL = _mcp_surfacing_rollup_trigger_ddl()

_MCP_SURFACING_RESET_TRIGGER_DDL = (
    f"CREATE TRIGGER IF NOT EXISTS {_MCP_SURFACING_RESET_TRIGGER} "
    f"AFTER DELETE ON {_DAILY_TABLE} FOR EACH ROW "
    "WHEN OLD.source = 'mcp' COLLATE BINARY BEGIN "
    f"DELETE FROM {_MCP_SURFACING_DAILY_TABLE} "
    "WHERE day = OLD.day AND server = OLD.server AND tool = OLD.tool; END"
)

_MCP_SURFACING_TRIGGER_STORED_SQL = {
    name: ddl.replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1)
    for name, ddl in (
        (_MCP_SURFACING_ROLLUP_TRIGGER, _MCP_SURFACING_ROLLUP_TRIGGER_DDL),
        (_MCP_SURFACING_RESET_TRIGGER, _MCP_SURFACING_RESET_TRIGGER_DDL),
    )
}

# The calls of a daily bucket, as the totals count them.
_DAILY_CALLS = f"({_finite_total('legacy_calls')} + {_finite_total('structured_calls')})"
# Its errors, kept within its calls. The cast keeps a fractional value (only an
# outside write stores one) from making the seeded counts fractional. The split
# takes ``is_error`` to have been 0 or 1, which is all STM writes.
_DAILY_ERRORS = f"CAST(min(max({_finite_total('errors')}, 0), {_DAILY_CALLS}) AS INTEGER)"

_MCP_SURFACING_SEEDS = tuple(
    f"INSERT INTO {_MCP_SURFACING_DAILY_TABLE} (day, server, tool, kind, calls) "
    f"SELECT day, server, tool, {kind}, {calls} FROM {_DAILY_TABLE} "
    f"WHERE source = 'mcp' COLLATE BINARY AND {calls} > 0 "
    "ON CONFLICT (day, server, tool, kind) DO NOTHING"
    for kind, calls in (
        (_MCP_KIND_EXCLUDED, _DAILY_ERRORS),
        (_MCP_KIND_NOT_KEPT, f"({_DAILY_CALLS} - {_DAILY_ERRORS})"),
    )
)

# ── Response-cache counts (#1329) ──────────────────────────────────────────
#
# Cache hits, misses and unstorable misses never become ``proxy_metrics`` rows
# (a hit runs none of the pipeline, #558), so no trigger can roll them up. The
# live tracker buffers them per ``(UTC day, server, tool)`` and writes them with
# a direct UPSERT, inside the transaction of the next metrics row it records
# (``MetricsStore.record(..., cache_deltas=)``), or on their own
# (``record_cache_counts``) from the periodic flush and at shutdown. Never pruned. The UPSERT adds to what is there, so
# several proxy processes sharing the file count correctly; an older binary
# writes nothing here, which is why the coverage start is recorded.
#
# ``cache_rollup_installed_at`` in ``metrics_meta`` is written only in the
# transaction that first creates the table. A table that already exists without
# it (the marker was erased) keeps an unknown start: writing "now" would claim
# its rows began later than they did.
#
# The three ``surfacing_*`` counters (#1811) describe the hits in ``hits``: how
# many recorded what surfacing added to them, how many of those added anything,
# and the characters added. A table from before them gains the columns with
# ``ADD COLUMN``; its hits, and those an older binary keeps adding through its
# own UPSERT, count as unrecorded.
_CACHE_DAILY_TABLE = "proxy_cache_daily"
_CACHE_INSTALLED_KEY = "cache_rollup_installed_at"
_CACHE_SURFACING_COUNTERS = (
    "surfacing_recorded_hits",
    "surfacing_adding_hits",
    "surfacing_added_chars",
)
_CACHE_EVENT_COUNTERS = ("hits", "hit_chars", "misses", "unstorable")
_CACHE_COUNTERS = (*_CACHE_EVENT_COUNTERS, *_CACHE_SURFACING_COUNTERS)

_CACHE_DAILY_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {_CACHE_DAILY_TABLE} (\n"
    "    day TEXT NOT NULL,\n"
    "    server TEXT NOT NULL,\n"
    "    tool TEXT NOT NULL,\n"
    + "".join(f"    {c} INTEGER DEFAULT 0,\n" for c in _CACHE_COUNTERS)
    + "    PRIMARY KEY (day, server, tool)\n"
    ") WITHOUT ROWID"
)

_CACHE_UPSERT = (
    f"INSERT INTO {_CACHE_DAILY_TABLE} (day, server, tool, {', '.join(_CACHE_COUNTERS)}) "
    f"VALUES (?, ?, ?, {', '.join('?' for _ in _CACHE_COUNTERS)}) "
    "ON CONFLICT (day, server, tool) DO UPDATE SET "
    + ", ".join(f"{c} = COALESCE({c}, 0) + excluded.{c}" for c in _CACHE_COUNTERS)
)

_ROLLUP_OBJECT_NAMES = (
    _DAILY_TABLE,
    _ROLLUP_TRIGGER,
    _STATUS_DAILY_TABLE,
    _STATUS_ROLLUP_TRIGGER,
    _STATUS_RESET_TRIGGER,
    _CACHE_DAILY_TABLE,
    _SURFACING_DAILY_TABLE,
    _SURFACING_ROLLUP_TRIGGER,
    _SURFACING_RESET_TRIGGER,
    _MCP_SURFACING_DAILY_TABLE,
    _MCP_SURFACING_ROLLUP_TRIGGER,
    _MCP_SURFACING_RESET_TRIGGER,
)


def _schema_fingerprint() -> str:
    """Describe the schema ``initialize`` would produce, as a stable string.

    Covers exactly what the slow path can apply: the set of column *names*, the
    index names, the rollup objects and the cache table's counters, plus the
    epoch. Derived from ``_MIGRATIONS`` rather than
    hand-maintained, so adding a column invalidates every stamped DB on its own
    with no version to bump — see ``_SCHEMA_EPOCH`` for what it deliberately
    does not cover. Plain text, not a hash, so a stale stamp is readable with
    ``sqlite3 proxy_metrics.db 'SELECT * FROM metrics_meta'``.
    """
    columns = ",".join(sorted(_BASE_COLUMNS | set(_MIGRATIONS)))
    rollup = ",".join(_ROLLUP_OBJECT_NAMES)
    cache = ",".join(_CACHE_COUNTERS)
    return f"{_SCHEMA_EPOCH}|{columns}|{','.join(_INDEX_NAMES)}|{rollup}|{cache}"


_SCHEMA_FINGERPRINT = _schema_fingerprint()


# Ceiling on how many inserts one per-write trim may cover. See
# ``MetricsStore._trim_interval``.
_MAX_TRIM_INTERVAL = 64


def _tristate(value: bool | None) -> int | None:
    """Map a tri-state bool to SQLite-friendly ``int | None``.

    ``None`` is preserved as SQL ``NULL``; ``True`` and ``False`` map to ``1``
    and ``0``. Readers must distinguish ``NULL`` (no outcome recorded) from
    ``0`` (recorded non-success).
    """
    if value is None:
        return None
    return 1 if value else 0


def _saved_ratio(original: int, compressed: int) -> float:
    """Fraction of chars removed by compression, guarding div-by-zero."""
    if original <= 0:
        return 0.0
    return round(1.0 - (compressed / original), 4)


_MEASUREMENT_CLASSIFIED = (
    "MCP rows: initial response text before surfacing; progressive follow-up reads excluded"
)
_MEASUREMENT_MIXED = (
    _MEASUREMENT_CLASSIFIED + "; includes unclassified legacy MCP rows whose progressive "
    "accounting basis is unknown, so saved ratios may mix incompatible measurements"
)


def read_compression_summary(
    db_path: Path,
    tool: str | None = None,
    source: str | None = None,
    *,
    with_hook_status: bool = False,
    with_mcp_strategies: bool = False,
) -> dict[str, object]:
    """Aggregate per-``(server, tool)`` compression stats read-only from disk.

    Unlike :meth:`MetricsStore.initialize`, this NEVER creates or migrates the
    DB — it opens the file read-only via the ``?mode=ro`` URI (mirroring
    :func:`memtomem_stm.surfacing.feedback_store.inspect_feedback_db`) so a CLI
    *read* command can't write DDL into the user's store. ``tune_connection``
    is deliberately not called: ``PRAGMA journal_mode=WAL`` would write, and a
    server-created DB is already in WAL mode (concurrent reads are safe).

    The returned dict always has the same keys so callers can render a stable
    shape. ``available`` is ``False`` when the file is missing or isn't a
    metrics DB; ``schema_outdated`` is ``True`` for a pre-migration DB that
    lacks the ``is_error`` column (added by :meth:`MetricsStore._migrate`), in
    which case ``error_count`` degrades to ``0`` rather than crashing.

    The optional ``tool`` filter matches the raw tool name, so it can span
    multiple servers that expose a same-named tool. The optional ``source``
    filter selects a provenance (``'mcp'`` proxied calls vs. ``'hook'`` native
    built-in tools). On a pre-``source`` DB the column is absent: a request for
    any source other than the legacy ``'mcp'`` default returns an empty (but
    ``available``) summary, since no row can carry that source.

    ``with_hook_status`` adds a ``hook_status`` key: the retained
    ``source='hook'`` rows grouped by ``(server, status)``, as
    ``{"scope": "retained", "rows": [...]}`` — see
    :func:`_read_hook_status` — read in the same snapshot as the totals, so
    the two describe the same rows. Under ``source=None`` they are the hook
    share of the totals. ``source='mcp'``, an unavailable summary or a failed
    read leaves it ``None``.

    ``with_mcp_strategies`` adds an ``mcp_strategies`` key the same way: the
    retained ``source='mcp'`` rows by recorded strategy, see
    :func:`_read_mcp_strategies`. ``source='hook'``, an unavailable summary or
    a failed read leaves it ``None``.
    """
    return _read_compression(
        db_path,
        tool=tool,
        source=source,
        all_time=False,
        with_hook_status=with_hook_status,
        with_mcp_strategies=with_mcp_strategies,
    )


def read_compression_all_time(
    db_path: Path,
    tool: str | None = None,
    source: str | None = None,
    *,
    with_hook_status: bool = False,
    with_mcp_strategies: bool = False,
) -> dict[str, object]:
    """All-time compression totals: retained rows plus the daily rollup (#1316).

    Same read-only contract, filters and keys as :func:`read_compression_summary`
    with three differences:

    - ``available`` is ``False`` unless the rollup is whole — the daily table,
      this version's trigger and valid, consistent markers (see the notes at
      ``_ROLLUP_TRIGGER``) — so a DB this version has not opened yet, or one
      whose rollup was damaged and not yet rebuilt, never reports a partial
      history under an all-time label;
    - ``by_tool`` entries have no ``tuner_calls``: the tuner reads a time window,
      and a deleted row's tuner eligibility is not kept;
    - a ``rollup`` key describes coverage: ``installed``, ``installed_at``
      (epoch), ``lost_before_install`` (rows already trimmed when the trigger
      was created; ``None`` when unknown — the rollup was rebuilt after damage,
      or its markers re-created on a rollup that was already running),
      ``earliest_created_at`` (the earliest real timestamp among the counted
      rows, after filters), ``incomplete_before`` (from when the history is
      known complete — the installation, or the rebuild after damage —
      whenever the loss is not known to be 0, else ``None``; the loss is
      file-wide, so this holds under every filter and on an empty result) and
      ``unknown_date_calls`` (rows whose ``created_at`` was not a convertible
      timestamp; counted, but undated).

    ``with_hook_status`` behaves as in :func:`read_compression_summary`, and
    while the hook status rollup (#1442) passes ``_status_rollup_whole`` —
    its triggers this version's and its counts equal to the daily hook calls
    of every day, server and tool, file-wide — it also counts the trimmed
    hook rows, under ``"scope": "all_time"``, including ``not_kept`` rows for
    trimmed calls whose status was not kept. Otherwise, when the all-time
    totals themselves are available, it reports the retained rows, under
    ``"scope": "retained"``, which can then count fewer calls than the totals
    beside them.

    ``hook_surfacing`` adds the trimmed hook rows from their own rollup (#1812)
    and is ``None`` while that one cannot be shown to agree with the daily
    rollup (:func:`_read_rolled_up_hook_surfacing`); under ``source='mcp'`` it
    is zeros without that check, once the totals are available. ``mcp_surfacing``
    does the same with the rollup of the MCP rows (#1821,
    :func:`_read_rolled_up_mcp_surfacing`) and is zeros under
    ``source='hook'``; its ``not_kept_calls`` are successful trimmed calls whose
    value was not kept. Both are ``None`` on a file without the ``source`` or
    ``surfacing_added_chars`` column. ``context_query`` is not kept for trimmed rows and is
    always ``None``. No rollup keeps the strategy either, so ``mcp_strategies``
    counts the retained rows here too.
    """
    return _read_compression(
        db_path,
        tool=tool,
        source=source,
        all_time=True,
        with_hook_status=with_hook_status,
        with_mcp_strategies=with_mcp_strategies,
    )


def _cache_cell(value: object) -> int:
    """What one ``proxy_cache_daily`` cell adds to its counter.

    The writer only adds non-negative int deltas, so a count is a whole number
    of at least 0: an ``int``, or a ``float`` for a bucket the UPSERT pushed
    past int64 (SQLite then stores REAL), which ``int()`` converts exactly.
    Anything else only an outside write can store — ``NULL``, text, a blob,
    ``±inf``, ``nan``, a fractional or negative number — adds 0.
    """
    if isinstance(value, int):
        return value if value >= 0 else 0
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return 0


def _cache_surfacing(hits: int, cells: Sequence[object]) -> tuple[int, int, int]:
    """One bucket's ``(recorded hits, adding hits, added chars)``.

    ``cells`` holds the bucket's stored ``_CACHE_SURFACING_COUNTERS``. A cell
    that is not a count, or figures no writer can leave together (more recorded
    hits than hits, more adding hits than recorded ones, or characters that do
    not fit the adding hits), add nothing, so the bucket's hits count as
    unrecorded: not as a recorded zero, and not contradicting the lookups
    printed above them. Only the values as stored now are checked: the UPSERT
    adds to a damaged cell as it does for the other counters, so a later write
    can leave it looking whole.
    """
    recorded, adding, added = counts = [_cache_cell(cell) for cell in cells]
    whole = (
        counts == list(cells)
        and adding <= recorded <= hits
        and adding <= added
        and (adding > 0 or added == 0)
    )
    return (recorded, adding, added) if whole else (0, 0, 0)


def _locate_readable_db(db_path: Path, summary: dict[str, object]) -> Path | None:
    """The resolved DB path for a read-only reader, or ``None`` to return *summary* as is.

    Sets ``summary["path"]`` to the resolved path once it resolves. A path the
    OS cannot resolve or examine (``resolve()`` of a symlink loop raises on
    Python 3.12; ``stat()`` raises ``ELOOP`` or ``PermissionError`` on every
    version) is reported in ``summary["error"]``, like a DB that cannot be
    opened, rather than escaping into ``mms stats`` as a traceback (#1718).
    A missing file leaves ``error`` unset.
    """
    from memtomem_stm.surfacing.feedback_store import _locate_db

    try:
        resolved, exists = _locate_db(db_path)
    except (OSError, RuntimeError) as exc:
        summary["error"] = exception_summary(exc)
        return None
    summary["path"] = str(resolved)
    return resolved if exists else None


def read_cache_summary(db_path: Path, *, tool: str | None = None) -> dict[str, object]:
    """Response-cache counts persisted since ``proxy_cache_daily`` was created.

    Read-only (``?mode=ro``); never creates or migrates anything. The totals
    are all-time by construction (the table is never pruned) but cover only
    STM processes with #1329, and only what they wrote: counts are buffered
    until the next recorded call, the next periodic flush (every
    ``CACHE_FLUSH_INTERVAL_SECONDS``) or shutdown. ``installed_at`` is ``None`` when
    the coverage start is unknown (marker missing or unparseable), never a
    made-up time. ``storable_hit_rate`` is the live ``stm_proxy_stats``
    formula — ``hits / (hits + max(0, misses - unstorable))`` — or ``None``
    when that denominator is 0. ``tool`` matches the raw tool name across
    servers, like the compression reader's filter.

    The stored values are added exactly, as Python ints, each cell by
    :func:`_cache_cell`. That does not make a total exact when storage already
    rounded it: a bucket the UPSERT pushed past int64 is kept as REAL (adding 2
    to ``2**63 - 1`` stores ``2**63``).

    ``surfacing`` is what surfacing added to those hits (#1811):
    ``recorded_hits``, ``unrecorded_hits``, ``adding_hits`` and
    ``added_chars``. ``None`` when nothing was read or the table predates the
    counters (no writer of this version has opened the file).
    """
    summary: dict[str, object] = {
        "path": str(db_path),
        "available": False,
        "installed_at": None,
        "hits": 0,
        "hit_chars": 0,
        "misses": 0,
        "unstorable": 0,
        "storable_hit_rate": None,
        "surfacing": None,
        "error": None,
    }
    resolved = _locate_readable_db(db_path, summary)
    if resolved is None:
        return summary
    try:
        db = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        summary["error"] = exception_summary(exc)
        return summary
    try:
        db.execute("BEGIN")
        present = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (_CACHE_DAILY_TABLE,),
        ).fetchone()
        if present is None:
            return summary
        summary["available"] = True
        has_meta = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metrics_meta'"
        ).fetchone()
        if has_meta is not None:
            # Read as bytes: a value that is not valid UTF-8 would otherwise
            # fail the fetch and hide counters that are perfectly readable.
            row = db.execute(
                "SELECT CAST(value AS BLOB) FROM metrics_meta WHERE key = ?",
                (_CACHE_INSTALLED_KEY,),
            ).fetchone()
            try:
                installed_at = float(bytes(row[0]).decode("ascii")) if row is not None else None
            except (TypeError, ValueError):
                installed_at = None
            if installed_at is not None and math.isfinite(installed_at):
                summary["installed_at"] = installed_at
        if tool is not None and has_lone_surrogate(tool):
            return summary
        # Summed here, not by SQL: ``SUM`` raises past int64 and ``TOTAL`` is a
        # float that rounds past 2**53 or reaches inf, and either choice is made
        # for every column at once. The CASE only keeps text and blobs (which
        # may not even decode) from being fetched.
        present_columns = {row[1] for row in db.execute(f"PRAGMA table_info({_CACHE_DAILY_TABLE})")}
        with_surfacing = present_columns.issuperset(_CACHE_SURFACING_COUNTERS)
        counters = _CACHE_COUNTERS if with_surfacing else _CACHE_EVENT_COUNTERS
        cells = ", ".join(
            f"CASE WHEN typeof({c}) IN ('integer', 'real') THEN {c} END" for c in counters
        )
        sql = f"SELECT {cells} FROM {_CACHE_DAILY_TABLE}"
        params: tuple[str, ...] = ()
        if tool is not None:
            sql += " WHERE tool = ?"
            params = (tool,)
        totals = [0] * len(_CACHE_EVENT_COUNTERS)
        surfacing = [0] * len(_CACHE_SURFACING_COUNTERS)
        for row in db.execute(sql, params):
            for i, value in enumerate(row[: len(totals)]):
                totals[i] += _cache_cell(value)
            if with_surfacing:
                sizes = _cache_surfacing(_cache_cell(row[0]), row[len(totals) :])
                for i, value in enumerate(sizes):
                    surfacing[i] += value
        hits, hit_chars, misses, unstorable = totals
        if with_surfacing:
            recorded, adding, added = surfacing
            summary["surfacing"] = {
                "recorded_hits": recorded,
                "unrecorded_hits": hits - recorded,
                "adding_hits": adding,
                "added_chars": added,
            }
        summary.update(hits=hits, hit_chars=hit_chars, misses=misses, unstorable=unstorable)
        storable = hits + max(0, misses - unstorable)
        summary["storable_hit_rate"] = hits / storable if storable else None
    except sqlite3.Error as exc:
        summary["available"] = False
        summary["error"] = exception_summary(exc)
    finally:
        db.close()
    return summary


# Objects only a version that installs the daily rollup creates, all in the
# transaction that installs it: any of them left in a file means the rollup
# was installed there before, so its rows cannot be counted afresh. Taken from
# the fingerprint's list, so an object added there is a trace too.
_ROLLUP_TRACE_NAMES = _ROLLUP_OBJECT_NAMES


def _rollup_state(db: sqlite3.Connection) -> tuple[set[str], dict[str, object], bool]:
    """``(objects, markers, traced)`` for the daily rollup (see the notes above).

    ``objects`` holds ``metrics_meta``, the daily table and the trigger when
    they exist — the trigger only when its stored SQL is exactly this
    version's: renaming ``proxy_metrics`` or the daily table rewrites it, and
    it then feeds nothing the reader counts. ``markers`` holds the rollup keys
    present in ``metrics_meta``, read with ``text_factory = bytes`` (SQLite
    hands them over as UTF-8 whatever the DB's encoding), so a value that is
    not valid UTF-8 reads as ``None`` rather than failing the read.
    ``traced`` is whether anything shows an earlier installation: a rollup
    marker, valid or not, ``cache_rollup_installed_at``, or any of
    ``_ROLLUP_TRACE_NAMES`` in whatever form.
    ``metrics_meta`` itself is not a trace: older builds create it for the
    schema stamp.
    """
    # SQLite matches these names without regard to ASCII case, so a table
    # renamed to ``PROXY_METRICS_DAILY`` still occupies the daily table's name.
    # Stored SQL is compared inside SQLite here and wherever a trigger is
    # checked: fetching one that is not valid UTF-8 would raise.
    names = ("metrics_meta", *_ROLLUP_TRACE_NAMES)
    found = db.execute(
        "SELECT type, lower(name), sql IS ? "
        f"FROM sqlite_master WHERE lower(name) IN ({', '.join('?' for _ in names)})",
        (_ROLLUP_TRIGGER_STORED_SQL, *names),
    ).fetchall()
    objects: set[str] = set()
    for kind, name, is_current in found:
        if name == _ROLLUP_TRIGGER:
            if kind == "trigger" and is_current:
                objects.add(name)
        elif name in ("metrics_meta", _DAILY_TABLE) and kind == "table":
            objects.add(name)
    markers: dict[str, object] = {}
    cache_marker = False
    if "metrics_meta" in objects:
        previous = db.text_factory
        db.text_factory = bytes
        try:
            rows = db.execute(
                "SELECT key, value FROM metrics_meta WHERE key IN (?, ?, ?)", _ROLLUP_MARKER_KEYS
            ).fetchall()
            # Written in the transaction that installed the daily rollup.
            cache_marker = (
                db.execute(
                    "SELECT 1 FROM metrics_meta WHERE key = ?", (_CACHE_INSTALLED_KEY,)
                ).fetchone()
                is not None
            )
        finally:
            db.text_factory = previous
        markers = {str(_decoded(key)): _decoded(value) for key, value in rows}
    traced = (
        bool(markers) or cache_marker or any(name in _ROLLUP_TRACE_NAMES for _, name, _ in found)
    )
    return objects, markers, traced


def _rollup_whole(objects: set[str], markers: dict[str, object]) -> bool:
    """Whether the daily rollup is installed and has missed no delete since.

    The daily table, this version's trigger and ``metrics_meta`` must exist;
    the installation time must be a finite number and the loss a count or
    ``'unknown'``. ``rollup_complete_from`` is either absent — an installation
    from before that marker, complete from its installation — or a finite
    number no earlier than the installation (a repair keeps the installation
    time and moves only the boundary). A loss *count* is written only by a
    first installation, with one timestamp as both markers, so any other
    pairing with a count was not written by STM.
    """
    if not {"metrics_meta", _DAILY_TABLE, _ROLLUP_TRIGGER} <= objects:
        return False
    installed_at = _finite_float(markers.get(_ROLLUP_INSTALLED_KEY))
    lost = markers.get(_ROLLUP_LOST_KEY)
    if installed_at is None or not (lost == _ROLLUP_LOST_UNKNOWN or _lost_count(lost) is not None):
        return False
    if _ROLLUP_COMPLETE_FROM_KEY not in markers:
        return True
    complete_from = _finite_float(markers[_ROLLUP_COMPLETE_FROM_KEY])
    if complete_from is None or complete_from < installed_at:
        return False
    if _lost_count(lost) is not None:
        return markers[_ROLLUP_COMPLETE_FROM_KEY] == markers[_ROLLUP_INSTALLED_KEY]
    return True


def _rollup_coverage(
    db: sqlite3.Connection,
) -> tuple[float, int | None, float] | None:
    """``(installed_at, lost_before_install, complete_from)`` if whole, else None.

    ``complete_from`` is the installation time on a DB installed before the
    boundary marker existed. The installer's own test, so a state it would
    rebuild never reads as installed.
    """
    objects, markers, _ = _rollup_state(db)
    if not _rollup_whole(objects, markers):
        return None
    installed_at = _finite_float(markers[_ROLLUP_INSTALLED_KEY])
    complete_from = _finite_float(markers.get(_ROLLUP_COMPLETE_FROM_KEY, installed_at))
    if installed_at is None or complete_from is None:  # excluded by _rollup_whole
        return None
    return installed_at, _lost_count(markers[_ROLLUP_LOST_KEY]), complete_from


def _rollup_objects_intact(db: sqlite3.Connection, table: str, stored: Mapping[str, str]) -> bool:
    """Whether ``table`` is a table and each trigger has exactly the SQL in ``stored``."""
    wanted = [("table", table, None), *(("trigger", name, sql) for name, sql in stored.items())]
    return all(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = ? AND lower(name) = ? "
            "AND (? IS NULL OR sql IS ?)",
            (kind, name, sql, sql),
        ).fetchone()
        for kind, name, sql in wanted
    )


def _status_rollup_whole(db: sqlite3.Connection) -> bool:
    """Whether the hook status rollup (#1442) adds up to the daily rollup now.

    Three checks, all inside the caller's read snapshot:

    - the table exists, and both triggers exist with this version's stored SQL.
      A table with no trigger feeding it would under-count while looking
      complete, as for ``_rollup_whole``; a reset trigger a rename re-pointed
      would leave counts the totals no longer have after a reset.
    - every ``(day, server, tool)`` has as many status calls as the daily hook
      bucket has calls, counted as the totals count them
      (``legacy_calls + structured_calls``), in both directions. The objects
      alone cannot show this (#1547): a trigger dropped and later re-created
      with the same SQL — by this version's rebuild or an older one's — leaves
      the two tables apart by every delete one of them missed.

    In normal operation the counts always agree: both triggers fire on the same
    delete with the same day and key fallbacks, the seed copies each daily hook
    bucket, and the reset trigger deletes a bucket's status rows with it.
    A status table without a column the all-time read uses, or any SQLite
    error in the comparison (``SUM`` overflowing int64, say), means the rollup
    cannot be shown to agree, so it reads as not whole rather than failing the
    totals.

    Not detected: a status attributed wrongly inside a bucket whose count
    matches, and misses that cancel out within one bucket.
    """
    if not _rollup_objects_intact(db, _STATUS_DAILY_TABLE, _STATUS_TRIGGER_STORED_SQL):
        return False
    # Every column the all-time status read uses: without one that read would
    # fail and take the totals with it, where the retained read never touches
    # this table.
    columns = {row[1] for row in db.execute(f"PRAGMA table_info({_STATUS_DAILY_TABLE})")}
    if not _STATUS_READ_COLUMNS <= columns:
        return False
    try:
        return _calls_match_daily(db, _STATUS_DAILY_TABLE, "hook")
    except sqlite3.Error:
        return False


def _calls_match_daily(
    db: sqlite3.Connection, table: str, row_source: Literal["hook", "mcp"]
) -> bool:
    """Whether ``table`` has the calls of every daily ``row_source`` bucket, and no others."""
    daily = (
        f"SELECT day, server, tool, {_DAILY_CALLS} "
        f"FROM {_DAILY_TABLE} WHERE source = '{row_source}' COLLATE BINARY"
    )
    counted = (
        f"SELECT day, server, tool, SUM({_finite_total('calls')}) "
        f"FROM {table} GROUP BY day, server, tool"
    )
    return not any(
        db.execute(f"SELECT 1 FROM ({left} EXCEPT {right}) LIMIT 1").fetchone()
        for left, right in ((daily, counted), (counted, daily))
    )


def _fold_status(expr: str) -> str:
    """SQL mapping a stored status to a known name, ``'other'`` or NULL."""
    # The names are fixed identifiers, so interpolating them is safe.
    known = ", ".join(f"'{name}'" for name in sorted(HOOK_COMPRESSION_STATUSES))
    return (
        f"CASE WHEN {expr} IS NULL THEN NULL "
        # BINARY: an outside table may declare the column NOCASE, which
        # would let ``COMPRESSED`` through and print its own spelling.
        f"WHEN {expr} COLLATE BINARY IN ({known}) THEN {expr} "
        "ELSE 'other' END"
    )


def _read_hook_status(
    db: sqlite3.Connection, cols: Collection[str], tool: str | None, *, all_time: bool
) -> dict[str, object]:
    """``source='hook'`` rows grouped by ``(server, status)``.

    Returns ``{"scope": ..., "rows": [...]}``. ``scope`` is ``"all_time"`` when
    ``all_time`` is asked for and ``_status_rollup_whole`` holds — the
    retained rows plus ``proxy_metrics_hook_status_daily``, read in the same
    snapshot as the totals — and ``"retained"`` otherwise.

    Each row has ``server``, ``status``, ``not_kept``, ``calls`` and
    ``original_chars``. ``status`` is a name from ``HOOK_COMPRESSION_STATUSES``,
    ``None`` for a row that recorded none (written before the column existed),
    or ``"other"`` for any value outside the set — folded in SQL, before
    anything is decoded, so no caller renders a stored value verbatim and an
    undecodable one cannot fail the read. ``not_kept`` rows (all-time only)
    count trimmed calls whose status was not kept; their ``status`` is
    ``None``. Sizes pass through the same ``_finite`` guards and
    ``SUM``→``TOTAL`` fallback as the totals they sit beside. A DB that
    predates ``source`` has no hook rows.

    The filters match as the totals reader's do — the column's own collation
    on the retained half, the rollup table's BINARY keys on the other — so the
    counts describe the rows of the figure they are printed under.
    """
    scope = "all_time" if all_time and _status_rollup_whole(db) else "retained"
    result: dict[str, object] = {"scope": scope, "rows": []}
    if "source" not in cols:
        return result
    status = _fold_status(_STATUS_COLUMN) if _STATUS_COLUMN in cols else "NULL"
    where = "source = 'hook'"
    params: list[object] = []
    if tool is not None:
        where += " AND tool = ?"
        params.append(tool)
    inner = (
        f"SELECT server, {status} AS status, 0 AS not_kept, 1 AS calls, "
        f"{_finite('original_chars')} AS original_chars FROM proxy_metrics WHERE {where}"
    )
    if scope == "all_time":
        daily_where = " WHERE tool = ?" if tool is not None else ""
        inner += (
            " UNION ALL SELECT server, "
            # Only the two kinds that store no status read as NULL; any other
            # kind (none is written) is judged by its status like a value.
            f"CASE WHEN kind IN ({_STATUS_KIND_NULL}, {_STATUS_KIND_NOT_KEPT}) THEN NULL "
            f"ELSE {_fold_status('status')} END, "
            f"CASE WHEN kind = {_STATUS_KIND_NOT_KEPT} THEN 1 ELSE 0 END, "
            f"{_finite_total('calls')}, {_finite_total('original_chars')} "
            f"FROM {_STATUS_DAILY_TABLE}{daily_where}"
        )
        params = [*params, *params]
    statement = (
        "SELECT server, status, not_kept, {agg}(calls), {agg}(original_chars) "
        f"FROM ({inner}) GROUP BY server, status, not_kept"
    )
    try:
        rows = db.execute(statement.replace("{agg}", "SUM"), params).fetchall()
    except sqlite3.OperationalError as exc:
        if "integer overflow" not in str(exc):
            raise
        rows = db.execute(statement.replace("{agg}", "TOTAL"), params).fetchall()
    result["rows"] = [
        {
            "server": str(server),
            "status": None if not_kept else value,
            "not_kept": bool(not_kept),
            "calls": _count(calls),
            "original_chars": _count(orig),
        }
        for server, value, not_kept, calls, orig in rows
    ]
    return result


def _read_mcp_strategies(
    db: sqlite3.Connection, cols: Collection[str], tool: str | None
) -> dict[str, object] | None:
    """Retained ``source='mcp'`` rows grouped by ``(server, tool)`` and strategy.

    Returns ``{"scope": "retained", "rows": [...]}``, each row with ``server``,
    ``tool``, ``strategy``, ``is_error`` and ``calls``. The rows counted are the
    MCP ones behind the ``calls`` of ``by_tool``, so structured deliveries are
    left out, as they are there. ``strategy`` is the recorded
    ``compression_strategy``: ``None`` where the row has none, ``"other"`` for a
    value that is not text (none is written; ``bytes`` would not serialize).
    Error rows form one group per tool, with ``strategy`` ``None`` whatever they
    recorded.

    ``None`` when the read fails, such as on text that is not valid UTF-8: the
    breakdown is an addition to totals that are already read, and must not cost
    them.
    """
    label = "NULL"
    if "compression_strategy" in cols:
        label = (
            "CASE WHEN compression_strategy IS NULL THEN NULL "
            "WHEN typeof(compression_strategy) = 'text' THEN compression_strategy "
            "ELSE 'other' END"
        )
    is_error = "CASE WHEN is_error THEN 1 ELSE 0 END" if "is_error" in cols else "0"
    conditions = [f"NOT ({_structured_predicate(cols)})"]
    params: list[object] = []
    if "source" in cols:
        conditions.append("source = 'mcp'")
    if tool is not None:
        conditions.append("tool = ?")
        params.append(tool)
    try:
        rows = db.execute(
            "SELECT server, tool, CASE WHEN failed THEN NULL ELSE label END AS strategy, "
            "failed, COUNT(*) "
            f"FROM (SELECT server, tool, {label} AS label, {is_error} AS failed "
            f"FROM proxy_metrics WHERE {' AND '.join(conditions)}) "
            "GROUP BY server, tool, strategy, failed",
            params,
        ).fetchall()
    except sqlite3.Error:
        return None
    return {
        "scope": "retained",
        "rows": [
            {
                "server": server,
                "tool": tool_name,
                "strategy": strategy,
                "is_error": bool(failed),
                "calls": calls,
            }
            for server, tool_name, strategy, failed, calls in rows
        ],
    }


def _read_added_by_surfacing(
    db: sqlite3.Connection,
    cols: Collection[str],
    where: str,
    params: list[object],
    *,
    source: str | None,
    row_source: Literal["hook", "mcp"],
) -> dict[str, Any]:
    """What surfacing added on the ``row_source`` rows selected by ``where``.

    The counts and sums describe that source's text rows: those outside
    structured delivery, whose sizes ``saved_chars`` sums, and for ``'mcp'``
    only successful ones, since an error is never surfaced. A row is
    *recorded* when its sizes
    and ``surfacing_added_chars`` are stored as integers and the added value is
    not negative; NULL (a writer without the column), text, a blob, a real or
    a negative value leave it *unrecorded*. Only integers or NULL leave SQLite,
    so no stored value can fail to decode, and a size goes through ``_finite``
    exactly as the totals' does, so a recorded row's sizes are the ones
    ``saved_chars`` counts. The rows are fetched, not summed in SQL, and added
    up as Python integers: no int64 overflow, and no ``TOTAL`` fallback that
    could make these values approximate.

    Called inside the caller's read transaction, after its totals, so both
    describe one snapshot. When ``source`` selects the other source no row can
    match and nothing is read. Requires both the ``source`` and
    ``surfacing_added_chars`` columns. Trimmed rows are not here: under all
    time :func:`_read_rolled_up_hook_surfacing` and
    :func:`_read_rolled_up_mcp_surfacing` count them.

    For ``'mcp'`` a ``structured`` entry counts the structured deliveries
    apart, without a saving: their sizes are serialized ones that
    ``saved_chars`` leaves out. Only the added value decides whether such a
    row is recorded. ``not_kept_calls`` is 0 here: it counts trimmed calls.
    """
    values: dict[str, Any] = {
        "recorded_calls": 0,
        "unrecorded_calls": 0,
        "adding_calls": 0,
        "added_chars": 0,
        "saved_chars": 0,
        "net_saved_chars": 0,
    }
    structured_values = {
        "recorded_calls": 0,
        "unrecorded_calls": 0,
        "adding_calls": 0,
        "added_chars": 0,
    }
    if row_source == "mcp":
        values["not_kept_calls"] = 0
        values["structured"] = structured_values
    if source not in (None, row_source):
        return values
    structured = _structured_predicate(cols)
    selected = f"source = '{row_source}'"
    if row_source == "hook":
        selected += f" AND NOT ({structured})"
    elif "is_error" in cols:
        selected += " AND is_error = 0"
    condition = f"{where} AND {selected}" if where else f" WHERE {selected}"
    original_total = compressed_total = 0
    for original, compressed, added, is_structured in db.execute(
        f"SELECT {', '.join(_recorded_terms())}, {structured} FROM proxy_metrics{condition}",
        params,
    ):
        if is_structured:
            if added is not None:
                structured_values["recorded_calls"] += 1
                structured_values["adding_calls"] += added > 0
                structured_values["added_chars"] += added
            else:
                structured_values["unrecorded_calls"] += 1
        elif original is not None and compressed is not None and added is not None:
            values["recorded_calls"] += 1
            values["adding_calls"] += added > 0
            values["added_chars"] += added
            original_total += original
            compressed_total += compressed
        else:
            values["unrecorded_calls"] += 1
    values["saved_chars"] = original_total - compressed_total
    values["net_saved_chars"] = values["saved_chars"] - values["added_chars"]
    return values


def _read_rolled_up_hook_surfacing(
    db: sqlite3.Connection, tool: str | None
) -> dict[str, int] | None:
    """What surfacing added on the trimmed hook text rows, or None.

    None when the rollup (#1812) cannot be shown to agree with the daily one:
    its table or a trigger is missing, a trigger is not this version's, a row
    has no daily hook bucket or shares one, a bucket holds counts its trigger
    could not have left beside the daily ``legacy_calls``, or SQLite fails on
    the comparison.
    The check is file-wide; ``tool`` only selects what is added up.

    A counter leaves SQLite only when stored as an integer, so a fractional,
    text or non-finite one fails the check, and the sums are Python integers.
    A bucket sum past int64, which the trigger's ``+`` turns REAL, fails it too.

    Called inside the caller's read transaction, like the retained half.
    """
    values = dict.fromkeys((*_SURFACING_COUNTERS, "unrecorded_calls"), 0)
    same_bucket = "d.day = s.day AND d.server = s.server AND d.tool = s.tool"
    counters = ", ".join(_stored_integer(f"s.{name}") for name in _SURFACING_COUNTERS)
    selected = "1" if tool is None else "d.tool = ?"
    try:
        if not _rollup_objects_intact(db, _SURFACING_DAILY_TABLE, _SURFACING_TRIGGER_STORED_SQL):
            return None
        # No key guards a table STM did not create: two rows of one bucket would
        # each fit it alone and count its calls twice.
        if db.execute(
            f"SELECT 1 FROM {_SURFACING_DAILY_TABLE} "
            "GROUP BY day, server, tool HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone():
            return None
        if db.execute(
            f"SELECT 1 FROM {_SURFACING_DAILY_TABLE} s WHERE NOT EXISTS "
            f"(SELECT 1 FROM {_DAILY_TABLE} d WHERE d.source = 'hook' COLLATE BINARY "
            f"AND {same_bucket}) LIMIT 1"
        ).fetchone():
            return None
        for wanted, calls, has_row, recorded, adding, added, saved in db.execute(
            f"SELECT {selected}, {_stored_integer('d.legacy_calls')}, s.day IS NOT NULL, "
            f"{counters} FROM {_DAILY_TABLE} d LEFT JOIN {_SURFACING_DAILY_TABLE} s "
            f"ON {same_bucket} WHERE d.source = 'hook' COLLATE BINARY",
            () if tool is None else (tool,),
        ):
            if calls is None or calls < 0:
                return None
            if not has_row:
                recorded = adding = added = saved = 0
            elif (
                None in (recorded, adding, added, saved)
                or not 1 <= recorded <= calls
                or not 0 <= adding <= recorded
                or added < adding
                or (added == 0) != (adding == 0)
            ):
                return None
            if wanted:
                values["recorded_calls"] += recorded
                values["unrecorded_calls"] += calls - recorded
                values["adding_calls"] += adding
                values["added_chars"] += added
                values["saved_chars"] += saved
    except sqlite3.Error:
        return None
    return values


def _read_rolled_up_mcp_surfacing(
    db: sqlite3.Connection, tool: str | None
) -> dict[str, Any] | None:
    """What surfacing added on the trimmed MCP rows, or None.

    The shape of :func:`_read_added_by_surfacing` for ``'mcp'``, without the
    net. None when the rollup (#1821) cannot be shown to agree with the daily
    one: its table or a trigger is missing, a trigger is not this version's, a
    bucket's calls differ from the daily ones in either direction, a row holds
    a kind or counts its trigger and seed could not have left, or SQLite fails
    on any of it. The check is file-wide; ``tool`` only selects what is added up.

    As in :func:`_read_rolled_up_hook_surfacing`, a counter leaves SQLite only
    when stored as an integer, and the sums are Python integers. Called inside
    the caller's read transaction, like the retained half.
    """
    text = dict.fromkeys((*_SURFACING_COUNTERS, "unrecorded_calls"), 0)
    structured = dict.fromkeys(
        ("recorded_calls", "unrecorded_calls", "adding_calls", "added_chars"), 0
    )
    not_kept = 0
    counters = ", ".join(_stored_integer(name) for name in _MCP_SURFACING_COUNTERS)
    # BINARY, as the daily table's keys are, whatever an outside table declares.
    selected = "1" if tool is None else "tool = ? COLLATE BINARY"
    try:
        if not _rollup_objects_intact(
            db, _MCP_SURFACING_DAILY_TABLE, _MCP_SURFACING_TRIGGER_STORED_SQL
        ) or not _calls_match_daily(db, _MCP_SURFACING_DAILY_TABLE, "mcp"):
            return None
        for wanted, kind, calls, recorded, adding, added, saved in db.execute(
            f"SELECT {selected}, kind, {counters} FROM {_MCP_SURFACING_DAILY_TABLE}",
            () if tool is None else (tool,),
        ):
            if (
                None in (calls, recorded, adding, added, saved)
                or not 0 <= adding <= recorded <= calls
                or added < adding
                or (added == 0) != (adding == 0)
                or (saved != 0 and (kind != _MCP_KIND_TEXT or recorded == 0))
            ):
                return None
            if kind in (_MCP_KIND_TEXT, _MCP_KIND_STRUCTURED):
                if wanted:
                    values = text if kind == _MCP_KIND_TEXT else structured
                    values["recorded_calls"] += recorded
                    values["unrecorded_calls"] += calls - recorded
                    values["adding_calls"] += adding
                    values["added_chars"] += added
                    text["saved_chars"] += saved
            elif kind not in (_MCP_KIND_EXCLUDED, _MCP_KIND_NOT_KEPT) or recorded:
                return None
            elif wanted and kind == _MCP_KIND_NOT_KEPT:
                not_kept += calls
    except sqlite3.Error:
        return None
    return {**text, "not_kept_calls": not_kept, "structured": structured}


def _add_trimmed(retained: dict[str, Any], trimmed: Mapping[str, Any] | None) -> Any:
    """``retained`` with the trimmed counts added, or None when they are not known."""
    if trimmed is None:
        return None
    for name, value in trimmed.items():
        if isinstance(value, Mapping):
            _add_trimmed(retained[name], value)
        else:
            retained[name] += value
    if "net_saved_chars" in retained:
        retained["net_saved_chars"] = retained["saved_chars"] - retained["added_chars"]
    return retained


def _read_compression(
    db_path: Path,
    *,
    tool: str | None,
    source: str | None,
    all_time: bool,
    with_hook_status: bool = False,
    with_mcp_strategies: bool = False,
) -> dict[str, object]:
    summary: dict[str, object] = {
        "path": str(db_path),
        "available": False,
        "schema_outdated": False,
        "total_calls": 0,
        "error_count": 0,
        "initial_response_calls": 0,
        "unclassified_mcp_calls": 0,
        "measurement": _MEASUREMENT_CLASSIFIED,
        "total_original_chars": 0,
        "total_compressed_chars": 0,
        "saved_chars": 0,
        "saved_ratio": 0.0,
        "by_tool": [],
        "error": None,
        "structured_delivery": {
            "calls": 0,
            "original_chars": 0,
            "serialized_base_chars": 0,
            "wire_bytes": 0,
        },
        # ``{"observed": n, "agent": m}`` over the retained ``source='mcp'``
        # rows among these totals: the rows that record whether the caller
        # supplied ``_context_query``, and how many did. ``None`` where the
        # figure does not exist — all time (it is not rolled up) and a hook
        # summary — or was not read.
        "context_query": None,
        # What surfacing added on the hook rows and on the MCP rows among these
        # totals, read with them (see ``_read_added_by_surfacing``). ``None``
        # unless the read of a file with the column completed. Under all time
        # each also needs its rollup to agree with the daily one, except under
        # a ``source`` that has none of its rows to count.
        "hook_surfacing": None,
        "mcp_surfacing": None,
    }
    rollup: dict[str, object] = {
        "installed": False,
        "installed_at": None,
        "lost_before_install": None,
        "earliest_created_at": None,
        "incomplete_before": None,
        "unknown_date_calls": 0,
    }
    if all_time:
        summary["rollup"] = rollup
    if with_hook_status:
        summary["hook_status"] = None
    if with_mcp_strategies:
        summary["mcp_strategies"] = None
    want_strategies = with_mcp_strategies and source in (None, "mcp")
    # The hook rows among these totals: all of them under ``source='hook'``,
    # the hook share under no filter. Under ``'mcp'`` there are none, so the
    # value stays ``None`` rather than describing rows the totals exclude.
    want_status = with_hook_status and source in (None, "hook")
    resolved = _locate_readable_db(db_path, summary)
    if resolved is None:
        return summary

    try:
        db = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        summary["error"] = exception_summary(exc)
        return summary

    try:
        # One read transaction, so the status groups, the surfacing-size rows
        # and the rollup's coverage below describe the same rows as the totals
        # even while a writer appends, trims or rebuilds the rollup.
        db.execute("BEGIN")
        cols = {row[1] for row in db.execute("PRAGMA table_info(proxy_metrics)")}
        if "original_chars" not in cols:
            # Missing file would have returned above; an empty column set here
            # means the file exists but isn't a recognizable metrics DB.
            return summary
        has_is_error = "is_error" in cols
        has_source = "source" in cols
        # ``schema_outdated`` flags ONLY the missing ``is_error`` column (its
        # historical meaning: "error counts degraded to 0"). A DB that has
        # ``is_error`` but predates ``source`` still reports accurate error
        # counts, so it must not raise this flag — the missing-``source`` case is
        # handled by the ``source``-filter guard below, not this flag.
        summary["schema_outdated"] = not has_is_error

        if all_time:
            coverage = _rollup_coverage(db)
            if coverage is None:
                return summary
            installed_at, lost, complete_from = coverage
            rollup["installed"] = True
            rollup["installed_at"] = installed_at
            rollup["lost_before_install"] = lost
            # Rows can be missing only from before the boundary, and only if
            # the loss is not known to be zero (unknown counts as "some"). A
            # lost row's tool, source and date are unknown, so neither a filter
            # nor the rows still counted can rule it out (#1527).
            rollup["incomplete_before"] = complete_from if lost != 0 else None

        if (tool is not None and has_lone_surrogate(tool)) or (
            source is not None and has_lone_surrogate(source)
        ):
            # An unencodable filter cannot be bound as a SQLite parameter and
            # can never match a stored row (the write path refuses such
            # identifiers), so report the same empty-but-available shape as the
            # sibling guard below. Placed AFTER ``schema_outdated`` so the two
            # empty-summary exits describe the DB identically — a pre-migration
            # DB is outdated regardless of which filter came back empty.
            # ``mms stats`` refuses this at the CLI boundary; direct callers of
            # this reader still land here.
            summary["available"] = True
            if want_status:
                summary["hook_status"] = _read_hook_status(db, (), tool, all_time=all_time)
            if want_strategies:
                summary["mcp_strategies"] = {"scope": "retained", "rows": []}
            return summary

        if source is not None and not has_source and source != "mcp":
            # Pre-``source`` DB: every row is the legacy ``'mcp'`` default, so a
            # request for any other provenance matches nothing. Report an empty
            # but available summary rather than over-counting every legacy row.
            summary["available"] = True
            if want_status:
                summary["hook_status"] = _read_hook_status(db, (), tool, all_time=all_time)
            return summary

        conditions: list[str] = []
        params: list[object] = []
        if tool is not None:
            conditions.append("tool = ?")
            params.append(tool)
        if source is not None and has_source:
            conditions.append("source = ?")
            params.append(source)
        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        terms = _row_terms(cols)
        live = [f"{terms[name]} AS {name}" for name in _ROLLUP_COUNTERS]
        inner_params: list[object] = []
        if all_time:
            _day, epoch = _created_at_terms()
            live.append(f"{epoch} AS min_created_at")
            live.append(f"CASE WHEN {epoch} IS NULL THEN 1 ELSE 0 END AS unknown_date_calls")
            # The same rule on this half: a counter blanked or overwritten from
            # outside contributes 0 instead of turning the total non-finite.
            daily = [
                *(_finite_total(name) for name in _ROLLUP_COUNTERS),
                "min_created_at",
                f"CASE WHEN day = '{_UNKNOWN_DAY}' THEN {_finite_total('calls')} ELSE 0 END",
            ]
            # One statement over both halves, so a trim that moves rows from the
            # raw table into the rollup between two reads cannot count them
            # twice or not at all.
            inner = (
                f"SELECT server, tool, {', '.join(live)} FROM proxy_metrics{where} "
                f"UNION ALL SELECT server, tool, {', '.join(daily)} FROM {_DAILY_TABLE}{where}"
            )
            inner_params = [*params, *params]
            extra = "0, MIN(min_created_at), {agg}(unknown_date_calls)"
            context_query = "0, 0"
        else:
            # The calls the tuner's profiles count: every row but a
            # metadata/native bypass, which ``get_tool_profiles`` drops (#1122).
            # A DB without the column predates the label, so all of its rows
            # count.
            if "compression_strategy" in cols:
                live.append(
                    "CASE WHEN compression_strategy IS NOT ? "
                    "AND compression_strategy IS NOT ? THEN 1 ELSE 0 END AS tuner_calls"
                )
                inner_params = [METADATA_BYPASS_STRATEGY, STRUCTURED_BYPASS_STRATEGY]
            else:
                live.append("1 AS tuner_calls")
            # Counted in the statement that counts the calls, so a line printed
            # under a total cannot describe rows that total has not seen. Only
            # MCP rows: ``mms hook`` never stamps the column, and a hook row
            # carrying a value anyway is not a proxied call.
            if "context_query_source" in cols:
                proxied = "source = 'mcp' AND " if has_source else ""
                live.append(
                    f"CASE WHEN {proxied}context_query_source IS NOT NULL "
                    "THEN 1 ELSE 0 END AS context_query_observed"
                )
                live.append(
                    f"CASE WHEN {proxied}context_query_source = '{CONTEXT_QUERY_AGENT}' "
                    "THEN 1 ELSE 0 END AS context_query_agent"
                )
            else:
                live.append("0 AS context_query_observed")
                live.append("0 AS context_query_agent")
            inner = f"SELECT server, tool, {', '.join(live)} FROM proxy_metrics{where}"
            inner_params = [*inner_params, *params]
            extra = "{agg}(tuner_calls), NULL, 0"
            context_query = "{agg}(context_query_observed), {agg}(context_query_agent)"
        # One statement, so the provenance counts and size totals share a
        # snapshot while the server appends rows.
        statement = (
            "SELECT server, tool, {agg}(legacy_calls), {agg}(legacy_original_chars), "
            "{agg}(legacy_compressed_chars), {agg}(errors), {agg}(classified_calls), "
            f"{{agg}}(unclassified_calls), {extra}, {{agg}}(structured_calls), "
            "{agg}(structured_original_chars), {agg}(structured_base_chars), "
            f"{{agg}}(structured_wire_bytes), {context_query} "
            f"FROM ({inner}) GROUP BY server, tool "
            "ORDER BY {agg}(calls) DESC"
        )
        try:
            rows = db.execute(statement.replace("{agg}", "SUM"), inner_params).fetchall()
        except sqlite3.OperationalError as exc:
            # ``SUM`` is exact but raises once rows that ``_finite`` admits add
            # past int64, which would take the whole summary down. Only then
            # fall back to ``TOTAL``: a float that never raises, approximate
            # past 2**53 — a size no real writer reaches, since sizes come from
            # ``len()``. ``_count`` turns its integral results back into ints.
            if "integer overflow" not in str(exc):
                raise
            rows = db.execute(statement.replace("{agg}", "TOTAL"), inner_params).fetchall()
        hook_surfacing = mcp_surfacing = None
        if has_source and _SURFACING_COLUMN in cols:
            hook_surfacing = _read_added_by_surfacing(
                db, cols, where, params, source=source, row_source="hook"
            )
            mcp_surfacing = _read_added_by_surfacing(
                db, cols, where, params, source=source, row_source="mcp"
            )
            if all_time and source in (None, "hook"):
                hook_surfacing = _add_trimmed(
                    hook_surfacing, _read_rolled_up_hook_surfacing(db, tool)
                )
            if all_time and source in (None, "mcp"):
                mcp_surfacing = _add_trimmed(mcp_surfacing, _read_rolled_up_mcp_surfacing(db, tool))
        hook_status = _read_hook_status(db, cols, tool, all_time=all_time) if want_status else None
        mcp_strategies = _read_mcp_strategies(db, cols, tool) if want_strategies else None
    except sqlite3.Error as exc:
        summary["error"] = exception_summary(exc)
        return summary
    finally:
        db.close()

    by_tool: list[dict[str, object]] = []
    total_calls = total_error = total_orig = total_comp = 0
    classified = unclassified = unknown_dates = 0
    query_observed = query_agent = 0
    earliest: float | None = None
    structured_totals = {
        "calls": 0,
        "original_chars": 0,
        "serialized_base_chars": 0,
        "wire_bytes": 0,
    }
    for (
        server,
        tool_name,
        calls,
        orig,
        comp,
        errors,
        known_calls,
        unknown_calls,
        tuner_calls,
        group_earliest,
        group_unknown_dates,
        structured_calls,
        structured_orig,
        structured_base,
        structured_wire,
        group_query_observed,
        group_query_agent,
    ) in rows:
        for k, v in zip(
            structured_totals, (structured_calls, structured_orig, structured_base, structured_wire)
        ):
            structured_totals[k] += _count(v)
        classified += _count(known_calls)
        unclassified += _count(unknown_calls)
        query_observed += _count(group_query_observed)
        query_agent += _count(group_query_agent)
        unknown_dates += _count(group_unknown_dates)
        if group_earliest is not None and (earliest is None or group_earliest < earliest):
            earliest = float(group_earliest)
        calls = _count(calls)
        orig = _count(orig)
        comp = _count(comp)
        errors = _count(errors)
        total_calls += calls
        total_error += errors
        total_orig += orig
        total_comp += comp
        entry: dict[str, object] = {
            "server": server,
            "tool": tool_name,
            "calls": calls,
            "original_chars": orig,
            "compressed_chars": comp,
            "saved_ratio": _saved_ratio(orig, comp),
        }
        if not all_time:
            entry["tuner_calls"] = _count(tuner_calls)
        by_tool.append(entry)

    summary["available"] = True
    summary["initial_response_calls"] = classified
    summary["unclassified_mcp_calls"] = unclassified
    if unclassified:
        summary["measurement"] = _MEASUREMENT_MIXED
    summary["structured_delivery"] = structured_totals
    summary["total_calls"] = total_calls + structured_totals["calls"]
    summary["error_count"] = total_error
    summary["total_original_chars"] = total_orig
    summary["total_compressed_chars"] = total_comp
    summary["saved_chars"] = total_orig - total_comp
    summary["saved_ratio"] = _saved_ratio(total_orig, total_comp)
    summary["by_tool"] = by_tool
    summary["hook_surfacing"] = hook_surfacing
    summary["mcp_surfacing"] = mcp_surfacing
    if not all_time and source != "hook":
        summary["context_query"] = {"observed": query_observed, "agent": query_agent}
    if with_hook_status:
        summary["hook_status"] = hook_status
    if with_mcp_strategies:
        summary["mcp_strategies"] = mcp_strategies
    if all_time:
        rollup["earliest_created_at"] = earliest
        rollup["unknown_date_calls"] = unknown_dates
    return summary


class MetricsStore:
    """SQLite-backed persistent metrics for proxy calls."""

    def __init__(
        self,
        db_path: Path,
        max_history: int = 10000,
        *,
        busy_timeout_ms: int | None = None,
        reconcile_on_init: bool = True,
    ) -> None:
        self._db_path = db_path
        self._max_history = max_history
        # ``reconcile_on_init=False`` is for openers whose ``max_history``
        # does NOT come from the effective proxy JSON — the ``mms hook`` path
        # builds an env-only STMConfig, so its (possibly default) cap must
        # not be applied to OTHER sources' retention at startup. Such openers
        # still trim their own source on write; only the cap-authoritative
        # openers (server lifespan, ``mms tune``) reconcile every source.
        self._reconcile_on_init = reconcile_on_init
        # Best-effort writers (the ``mms hook`` native-tool metrics path) pass a
        # small ``busy_timeout_ms`` so a locked shared ``proxy_metrics.db`` makes
        # initialize/record fast-fail (degrade to no row) instead of stalling the
        # host's synchronous tool call up to the shared 3000 ms busy timeout.
        # ``None`` keeps the long-lived-store default (5 s connect + 3000 ms busy).
        self._busy_timeout_ms = busy_timeout_ms
        self._db: sqlite3.Connection | None = None
        # A second connection with a short lock budget, for the periodic cache
        # flush (#1329): opened on first use, closed with the store, so the
        # main connection's budget is never changed and never needs restoring.
        self._fast_db: sqlite3.Connection | None = None
        self._fast_db_budget_ms: int | None = None
        # Readers and writers share ``self._lock`` defensively. Current
        # callers are all asyncio single-thread, but the connection uses
        # ``check_same_thread=False`` so any future move to a thread-pool
        # executor (or another thread-spawning caller) would race reads
        # against in-flight ``record()`` writes without this guard. The
        # uncontended acquire cost is negligible given cold-path call
        # frequency (tuner drift analysis + feedback correlation lookups).
        self._lock = threading.Lock()

    def initialize(self) -> None:
        """Open the DB, building or migrating the schema only when it is stale.

        Trade-off worth knowing about: because a current stamp short-circuits
        the DDL, this no longer re-creates a table, column or index that went
        missing *after* the stamp was written. It used to, incidentally — the
        unconditional ``IF NOT EXISTS`` cycle repaired such a DB on the next
        open. Only external damage gets there; nothing in this codebase drops
        them. What each kind of loss then looks like:

        - a dropped *column* or the whole ``proxy_metrics`` table is loud —
          ``record`` fails on its insert;
        - a dropped *index* is **silent**. ``record`` does not need one, so the
          only symptom is that its ``COUNT``/``ORDER BY`` scans and the reader
          aggregations get slower. Accepted knowingly: an index nothing drops
          is not worth a per-invocation check.
        - a damaged *daily rollup* — its table or trigger dropped, renamed or
          replaced, a marker deleted or made invalid — is not rebuilt either
          while the stamp stands; ``read_compression_all_time`` reports it as
          not installed until then, and the rebuild records the loss as
          unknown from that moment (see ``_install_rollup_and_stamp``). A
          deleted ``rollup_complete_from`` alone reads as an installation from
          before that marker existed.

        Repair is to clear the stamp alone
        (``DELETE FROM metrics_meta WHERE key = 'schema_fingerprint'``) and
        reopen, which rebuilds the indexes, the table, and every
        ``_MIGRATIONS`` column. It does **not** restore a dropped *base* column
        — ``_CREATE`` is ``IF NOT EXISTS`` and cannot alter an existing table —
        so that one case needs the file rebuilt. Clear only that key: the rollup
        markers beside it record when the history began, and once erased they
        cannot be reconstructed (see ``_install_rollup_and_stamp``). Losing
        ``metrics_meta`` itself needs no action beyond that: the probe reads it
        as "not current" and the slow path recreates it, with the loss count
        unknown.

        Paying the probe on every one of thousands of daily hook invocations to
        keep an accidental repair for a state nothing produces is the worse
        trade (#870).
        """
        self._db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        connect_timeout = (
            self._busy_timeout_ms / 1000.0 if self._busy_timeout_ms is not None else 5.0
        )
        db = sqlite3.connect(str(self._db_path), check_same_thread=False, timeout=connect_timeout)
        try:
            ensure_private_db_files(self._db_path)
            # Pass the budget IN rather than overriding the pragma afterwards
            # (#901): tuning's WAL retry spends the lock budget during this
            # call, so a later override would arrive after the wait it was
            # meant to shorten. A best-effort writer fast-fails on a locked DB —
            # the DDL/INSERT below then raise quickly and the caller degrades.
            if self._busy_timeout_ms is not None:
                tune_connection(db, busy_timeout_ms=int(self._busy_timeout_ms))
            else:
                tune_connection(db)
            if not self._schema_is_current(db):
                db.execute(_CREATE)
                db.execute(_INDEX)
                db.commit()
                # Run migrations against the local ``db`` before it is exposed
                # as ``self._db`` so a failure here falls through to the outer
                # except and leaves the store un-initialized.
                self._migrate(db)
                # ``source`` is a migrated column (absent from the base _CREATE),
                # so the index backing the per-source _trim scan can only be
                # created after _migrate has run.
                db.execute(_SOURCE_INDEX)
                db.execute(_SOURCE_ID_INDEX)
                self._install_rollup_and_stamp(db)
            # Reconcile every source once at startup: the per-write _trim only
            # covers the writer's own source, so an over-cap source that has
            # stopped receiving writes (e.g. after lowering max_history) would
            # otherwise never shrink. Gated: see reconcile_on_init in __init__.
            if self._reconcile_on_init:
                for (src,) in db.execute("SELECT DISTINCT source FROM proxy_metrics").fetchall():
                    self._trim_source(db, src)
        except Exception:
            db.close()
            raise
        self._db = db

    @staticmethod
    def _install_rollup_and_stamp(db: sqlite3.Connection) -> None:
        """Create the rollup objects and stamp the fingerprint in ONE transaction.

        Stamp LAST. For the base DDL and ``_migrate`` above this is an ORDERING
        guarantee, not an atomic one: each commits before this runs, so a
        failure part-way leaves that partial DDL committed. What ordering buys
        is that the stamp never becomes CURRENT for a schema whose build did not
        finish — a fresh DB is left with no stamp and an upgrading one keeps its
        old (now stale) value, and both read as "not current", so the next
        opener redoes the full path. Concurrent openers both land here and
        write the same value (the DDL is idempotent and _migrate tolerates the
        duplicate-column race), so last-writer-wins is a no-op.

        The rollup objects, by contrast, ARE atomic with the stamp: Python's
        sqlite3 opens no implicit transaction for DDL, so without the explicit
        ``BEGIN IMMEDIATE`` a failure between the statements could leave a
        daily table with no trigger feeding it — which a reader would take as
        complete history. Under the transaction, the table, the trigger, the
        installation marker and the stamp land together or not at all.

        The daily rollup's state is read first, under the same transaction, and
        decides what happens to it (see the notes at ``_ROLLUP_TRIGGER``):

        - whole: nothing, so an older binary's restamp, which sends the next
          opener back through here, never moves a marker. An installation from
          before ``rollup_complete_from`` existed gets that marker, equal to
          its installation time.
        - no trace of an earlier installation: a first installation.
          ``rollup_rows_lost_before_install`` counts rows deleted before the
          trigger existed: AUTOINCREMENT ids are never reused once committed,
          so ``sqlite_sequence.seq - COUNT(*)`` is how many rows already left
          the table. Zero means the history is complete from the first row.
          One timestamp is written as both the installation time and the start
          of the complete history.
        - anything in between — a trigger missing or not this version's, a
          missing daily table, a marker missing, invalid or inconsistent: rows
          may have been trimmed unrolled at any time, and no formula over what
          is left can say how many (``seq - COUNT(*)`` would count every
          rolled-up row as lost, subtracting the daily ``calls`` would still
          count rows cleared by a history reset). The trigger is re-created,
          the loss is recorded as unknown — which the reader reports as
          ``None`` and treats as "some" — and the history is complete only from
          now. A valid installation time is kept; the boundary is never
          written earlier than it or than a valid earlier boundary, so a clock
          that went back can neither make the markers inconsistent nor shrink
          a period already known to be uncertain.
        """
        db.execute("BEGIN IMMEDIATE")
        try:
            objects, markers, traced = _rollup_state(db)
            whole = _rollup_whole(objects, markers)
            first_install = not whole and not traced
            if not whole:
                db.execute(f"DROP TRIGGER IF EXISTS {_ROLLUP_TRIGGER}")
            db.execute(_META_CREATE)
            db.execute(_DAILY_CREATE)
            db.execute(_ROLLUP_TRIGGER_DDL)
            MetricsStore._install_status_rollup(db)
            MetricsStore._install_cache_rollup(db)
            MetricsStore._install_surfacing_rollup(db)
            MetricsStore._install_mcp_surfacing_rollup(db)
            values: dict[str, str] = {}
            if whole:
                if _ROLLUP_COMPLETE_FROM_KEY not in markers:
                    values[_ROLLUP_COMPLETE_FROM_KEY] = str(markers[_ROLLUP_INSTALLED_KEY])
            elif first_install:
                lost = db.execute(
                    "SELECT max(0, COALESCE((SELECT seq FROM sqlite_sequence "
                    "WHERE name = 'proxy_metrics'), 0) - (SELECT COUNT(*) FROM proxy_metrics))"
                ).fetchone()[0]
                now = str(time.time())
                values = {
                    _ROLLUP_INSTALLED_KEY: now,
                    _ROLLUP_LOST_KEY: str(int(lost)),
                    _ROLLUP_COMPLETE_FROM_KEY: now,
                }
            else:
                now_at = time.time()
                old = markers.get(_ROLLUP_INSTALLED_KEY)
                installed = str(old) if _finite_float(old) is not None else str(now_at)
                # Never earlier than a boundary already recorded: after a clock
                # went back, an earlier one would declare part of a period
                # already known to be uncertain complete.
                candidates = [str(now_at), installed]
                previous_boundary = markers.get(_ROLLUP_COMPLETE_FROM_KEY)
                if _finite_float(previous_boundary) is not None:
                    candidates.append(str(previous_boundary))
                values = {
                    _ROLLUP_INSTALLED_KEY: installed,
                    _ROLLUP_LOST_KEY: _ROLLUP_LOST_UNKNOWN,
                    _ROLLUP_COMPLETE_FROM_KEY: max(candidates, key=float),
                }
            db.executemany(
                "INSERT INTO metrics_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(values.items()),
            )
            db.execute(
                "INSERT INTO metrics_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_SCHEMA_FINGERPRINT_KEY, _SCHEMA_FINGERPRINT),
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise

    @staticmethod
    def _install_status_rollup(db: sqlite3.Connection) -> None:
        """Create the hook status rollup (#1442) inside the caller's transaction.

        The table is seeded only when it did not exist before this
        transaction, and the trigger is created after the seed: under the
        caller's ``BEGIN IMMEDIATE`` no trim can land between the two, so each
        trimmed hook call is either in the seed or rolled up by the trigger,
        never both. A later pass (an older binary's restamp sends the next
        opener back here) finds the table and seeds nothing.

        Nothing is created when ``proxy_metrics`` lacks the status column: a
        trigger that reads a missing ``OLD`` column is accepted at creation and
        then fails every delete. ``_migrate`` adds the column before this runs,
        so that case is a guard, not a path.
        """
        has_column = any(
            row[1] == _STATUS_COLUMN for row in db.execute("PRAGMA table_info(proxy_metrics)")
        )
        if not has_column:
            return
        first = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (_STATUS_DAILY_TABLE,),
            ).fetchone()
            is None
        )
        db.execute(_STATUS_DAILY_CREATE)
        if first:
            db.execute(_STATUS_SEED)
        # ``IF NOT EXISTS`` keeps a trigger whose SQL a rename rewrote — a reset
        # trigger still on the renamed daily table would leave status rows
        # behind on every documented reset — so one that is not this version's
        # is replaced. Under the caller's transaction no trim lands between the
        # drop and the create. Rows are left as they are: what they disagree on
        # is evidence, and ``_status_rollup_whole`` keeps the reader off them.
        MetricsStore._drop_other_triggers(db, _STATUS_TRIGGER_STORED_SQL)
        db.execute(_STATUS_ROLLUP_TRIGGER_DDL)
        db.execute(_STATUS_RESET_TRIGGER_DDL)

    @staticmethod
    def _drop_other_triggers(db: sqlite3.Connection, stored: Mapping[str, str]) -> None:
        """Drop each trigger named in ``stored`` whose SQL is not the one given there."""
        for trigger, sql in stored.items():
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'trigger' AND lower(name) = ? AND sql IS NOT ?",
                (trigger, sql),
            ).fetchall():
                db.execute(f'DROP TRIGGER IF EXISTS "{name.replace(chr(34), chr(34) * 2)}"')

    @staticmethod
    def _install_surfacing_rollup(db: sqlite3.Connection) -> None:
        """Create the hook surfacing rollup (#1812) inside the caller's transaction.

        As :meth:`_install_status_rollup`, without a seed: calls trimmed before
        the table existed are the daily ones it does not count. A table already
        there keeps its rows; ``_read_rolled_up_hook_surfacing`` judges them.
        """
        columns = {row[1] for row in db.execute("PRAGMA table_info(proxy_metrics)")}
        if _SURFACING_COLUMN not in columns:
            return
        db.execute(_SURFACING_DAILY_CREATE)
        MetricsStore._drop_other_triggers(db, _SURFACING_TRIGGER_STORED_SQL)
        db.execute(_SURFACING_ROLLUP_TRIGGER_DDL)
        db.execute(_SURFACING_RESET_TRIGGER_DDL)

    @staticmethod
    def _install_mcp_surfacing_rollup(db: sqlite3.Connection) -> None:
        """Create the MCP surfacing rollup (#1821) inside the caller's transaction.

        As :meth:`_install_status_rollup`: seeded only by the transaction that
        creates the table, before its trigger exists. The table is looked up
        without case, as SQLite resolves its name: seeding one that is there
        under another spelling would count its calls twice.
        """
        columns = {row[1] for row in db.execute("PRAGMA table_info(proxy_metrics)")}
        if _SURFACING_COLUMN not in columns:
            return
        first = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND lower(name) = ?",
                (_MCP_SURFACING_DAILY_TABLE,),
            ).fetchone()
            is None
        )
        db.execute(_MCP_SURFACING_DAILY_CREATE)
        if first:
            for seed in _MCP_SURFACING_SEEDS:
                db.execute(seed)
        MetricsStore._drop_other_triggers(db, _MCP_SURFACING_TRIGGER_STORED_SQL)
        db.execute(_MCP_SURFACING_ROLLUP_TRIGGER_DDL)
        db.execute(_MCP_SURFACING_RESET_TRIGGER_DDL)

    @staticmethod
    def _install_cache_rollup(db: sqlite3.Connection) -> None:
        """Create ``proxy_cache_daily`` (#1329) inside the caller's transaction,
        and stamp its coverage start only when this transaction creates it. A
        table from before a counter existed gains its column; the coverage
        start is not moved, since the hits it dates are still there."""
        first = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (_CACHE_DAILY_TABLE,),
            ).fetchone()
            is None
        )
        db.execute(_CACHE_DAILY_CREATE)
        present = {row[1] for row in db.execute(f"PRAGMA table_info({_CACHE_DAILY_TABLE})")}
        for counter in _CACHE_SURFACING_COUNTERS:
            if counter not in present:
                db.execute(
                    f"ALTER TABLE {_CACHE_DAILY_TABLE} ADD COLUMN {counter} INTEGER DEFAULT 0"
                )
        if first:
            db.execute(
                "INSERT INTO metrics_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                (_CACHE_INSTALLED_KEY, str(time.time())),
            )

    def _schema_is_current(self, db: sqlite3.Connection) -> bool:
        """Whether this DB already carries the schema ``initialize`` would build.

        One SELECT on a one-row table that lets the hot path skip the DDL +
        ``PRAGMA table_info`` + conditional-ALTER cycle. ``mms hook`` runs as a
        one-shot subprocess on every host built-in tool call, so that cycle ran
        thousands of times a day to reach a schema that had not changed since
        the first run (#870).

        Of the ``OperationalError``s, only a missing ``metrics_meta`` is treated
        as "not current" — that is a fresh or pre-#870 DB, and the slow path
        builds it. (An absent row or a stale value is not an error at all; both
        simply return ``False`` below.) Every other ``OperationalError``
        propagates rather than being retried as DDL: the
        caller would hit the same condition one statement later, and reporting
        it from the DDL instead of from here would name the wrong statement.
        The hook wraps this whole path in its own best-effort catch, so a
        propagated error still degrades to no row.

        Says nothing about whether the columns are really there: it reads the
        stamp, not the schema. See ``initialize`` for what that costs.
        """
        try:
            row = db.execute(
                "SELECT value FROM metrics_meta WHERE key = ?", (_SCHEMA_FINGERPRINT_KEY,)
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
            return False
        return bool(row) and str(row[0]) == _SCHEMA_FINGERPRINT

    def _migrate(self, db: sqlite3.Connection) -> None:
        """Add columns introduced after initial schema (idempotent).

        Idempotency is guaranteed per-column via ``PRAGMA table_info`` — a
        column that already exists is skipped, so running this against an
        already-migrated DB executes no ALTER statements. The existence check
        covers all migration states (fresh, pre-migration, already-migrated),
        and it — not the ``_SCHEMA_FINGERPRINT`` gate in ``initialize`` —
        decides *what* runs. The fingerprint only decides whether this method
        is worth calling at all; because it is derived from ``_MIGRATIONS``,
        adding a column below still requires no version bump.

        Boolean columns use ``INTEGER NOT NULL DEFAULT 0`` so existing rows
        get a deterministic value. Tri-state columns (``index_ok``,
        ``extract_ok``, ``surfacing_on_progressive_ok``) are nullable
        ``INTEGER DEFAULT NULL`` — ``NULL`` means no outcome was recorded,
        which readers must distinguish from ``0`` (recorded non-success).

        The ``table_info`` snapshot makes each ALTER conditional, but the
        check and the ALTER are not one atomic step across processes: two
        ``mms`` sessions starting right after a column-adding upgrade can
        both read the pre-migration schema before either ALTERs, and the
        loser's ALTER then raises ``duplicate column name``. That race is
        tolerated per-column below (the column exists afterwards either way,
        which is the desired end state); any other ``OperationalError`` is a
        real failure and propagates.
        """
        existing = self._existing_columns(db)
        for col, ddl in _MIGRATIONS.items():
            if col not in existing:
                try:
                    db.execute(ddl)
                except sqlite3.OperationalError as exc:
                    # A concurrent process won the race and added this column
                    # between our ``_existing_columns`` read and this ALTER —
                    # the column now exists, so treat the duplicate as a no-op.
                    if "duplicate column name" not in str(exc).lower():
                        raise
        db.commit()

    def _existing_columns(self, db: sqlite3.Connection) -> set[str]:
        """Current ``proxy_metrics`` column names — the migration snapshot.

        Its own method so the concurrent-migration race (a stale snapshot
        that misses a column another process just added) can be reproduced
        deterministically in tests.
        """
        return {row[1] for row in db.execute("PRAGMA table_info(proxy_metrics)")}

    def close(self) -> None:
        self._close_fast_db()
        if self._db:
            self._db.close()
            self._db = None

    def _fast_connection(self, busy_timeout_ms: int) -> sqlite3.Connection:
        """The short-budget connection, (re)opened for this budget and tuned
        like the main one (WAL, ``synchronous=NORMAL``), so a periodic commit
        costs what a per-call one does."""
        if self._fast_db is not None and self._fast_db_budget_ms != busy_timeout_ms:
            self._close_fast_db()
        if self._fast_db is None:
            fast = sqlite3.connect(
                str(self._db_path), check_same_thread=False, timeout=busy_timeout_ms / 1000.0
            )
            try:
                tune_connection(fast, busy_timeout_ms=busy_timeout_ms)
            except Exception:
                fast.close()
                raise
            self._fast_db, self._fast_db_budget_ms = fast, busy_timeout_ms
        return self._fast_db

    def _close_fast_db(self) -> None:
        fast, self._fast_db = self._fast_db, None
        self._fast_db_budget_ms = None
        if fast is not None:
            try:
                fast.close()
            except sqlite3.Error:
                logger.debug("Failed to close the metrics DB flush connection", exc_info=True)

    def record(self, metrics: CallMetrics, *, cache_deltas: CacheDeltas | None = None) -> bool:
        """Persist one per-call metrics row, plus any buffered cache counts.

        ``cache_deltas`` (from ``TokenTracker``, #1329) are UPSERTed into
        ``proxy_cache_daily`` in the same transaction, under a savepoint: a
        failing cache write is normally rolled back alone and does not cost the
        metrics row. If SQLite itself rolled the whole transaction back, the
        error propagates: that metrics row is lost (as any failed metrics write
        is) and ``TokenTracker`` keeps the cache counts for its next write.
        Returns whether the cache counts were committed (``True`` when there
        were none), so the caller can keep them for the next write.

        Synchronous sqlite write on the asyncio event loop: while it
        runs, every runnable coroutine stalls — other in-flight proxied
        calls included, not just the one that produced the row.
        Accepted for the current local single-MCP-client deployment,
        where call volume is low and a local WAL insert is far cheaper
        than the upstream call it accounts for. Multi-client serving
        (or materially higher concurrency) is the reopen trigger: move
        persistence off-loop (e.g. ``asyncio.to_thread``) — readers and
        writers here already share ``self._lock`` (see ``__init__``),
        so this store is lock-ready for that move.
        """
        if self._db is None:
            return False
        require_utf8_identifier(metrics.server, "server")
        require_utf8_identifier(metrics.tool, "tool")
        require_utf8_identifier(metrics.trace_id, "trace_id")
        require_utf8_identifier(metrics.compression_strategy, "compression_strategy")
        require_utf8_identifier(metrics.source, "source")
        require_utf8_identifier(metrics.compression_accounting, "compression_accounting")
        require_utf8_identifier(metrics.hook_compression_status, "hook_compression_status")
        require_utf8_identifier(metrics.context_query_source, "context_query_source")
        now = time.time()
        with self._lock:
            # The INSERT is under the rollback guard too: a statement-level
            # failure (an AFTER INSERT trigger's RAISE(FAIL)) leaves the row
            # pending in the open transaction, and the next commit, a cache
            # flush included, would otherwise publish it.
            try:
                cursor = self._db.execute(
                    "INSERT INTO proxy_metrics "
                    "(server, tool, original_chars, compressed_chars, cleaned_chars, "
                    "is_error, error_category, error_code, error_message, trace_id, "
                    "compression_strategy, strategy_auto_selected, "
                    "ratio_violation, scorer_fallback, "
                    "index_ok, index_error, chunks_indexed, "
                    "extract_ok, extract_error, "
                    "surfacing_on_progressive_ok, surface_error, source, created_at, "
                    "compression_accounting, delivery_format, wire_bytes, "
                    "hook_compression_status, context_query_source, "
                    "surfacing_added_chars) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        metrics.server,
                        metrics.tool,
                        metrics.original_chars,
                        metrics.compressed_chars,
                        metrics.cleaned_chars,
                        int(metrics.is_error),
                        metrics.error_category.value if metrics.error_category else None,
                        metrics.error_code,
                        (
                            escape_lone_surrogates(metrics.error_message)
                            if metrics.error_message is not None
                            else None
                        ),
                        metrics.trace_id,
                        metrics.compression_strategy,
                        _tristate(metrics.strategy_auto_selected),
                        int(metrics.ratio_violation),
                        int(metrics.scorer_fallback),
                        _tristate(metrics.index_ok),
                        (
                            escape_lone_surrogates(metrics.index_error)
                            if metrics.index_error is not None
                            else None
                        ),
                        metrics.chunks_indexed,
                        _tristate(metrics.extract_ok),
                        (
                            escape_lone_surrogates(metrics.extract_error)
                            if metrics.extract_error is not None
                            else None
                        ),
                        _tristate(metrics.surfacing_on_progressive_ok),
                        (
                            escape_lone_surrogates(metrics.surface_error)
                            if metrics.surface_error is not None
                            else None
                        ),
                        metrics.source,
                        now,
                        metrics.compression_accounting,
                        metrics.delivery_format,
                        metrics.wire_bytes,
                        metrics.hook_compression_status,
                        metrics.context_query_source,
                        metrics.surfacing_added_chars,
                    ),
                )
            except Exception:
                self._db.rollback()
                raise
            # One transaction for the insert and the trim it may trigger. If the
            # DELETE fails, the crossing row goes with it: left committed it
            # would become the next row's predecessor, land in the same bucket
            # and consume the crossing, so a failing trim could defer itself
            # indefinitely. Losing one best-effort metrics row is the cheaper
            # side of that trade. Also one commit instead of two.
            try:
                cache_committed = True
                if cache_deltas:
                    cache_committed = self._upsert_cache_counts_guarded(self._db, cache_deltas)
                if self._should_trim(metrics.source, cursor.lastrowid):
                    self._trim_statement(self._db, metrics.source)
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return cache_committed

    def _upsert_cache_counts_guarded(self, db: sqlite3.Connection, deltas: CacheDeltas) -> bool:
        """The cache UPSERTs under a savepoint of the open transaction.

        A failure rolls back to the savepoint (the metrics row stays) and
        returns ``False`` so the caller keeps the counts."""
        db.execute("SAVEPOINT cache_counts")
        try:
            self._upsert_cache_counts(db, deltas)
        except Exception:
            if not db.in_transaction:
                # SQLite already rolled the whole transaction back (e.g. a
                # RAISE(ROLLBACK) trigger), savepoint and metrics row with it:
                # re-raise the real error rather than "no such savepoint".
                raise
            db.execute("ROLLBACK TO cache_counts")
            db.execute("RELEASE cache_counts")
            logger.warning("Failed to persist cache counts; kept for the next write", exc_info=True)
            return False
        db.execute("RELEASE cache_counts")
        return True

    def _upsert_cache_counts(self, db: sqlite3.Connection, deltas: CacheDeltas) -> None:
        db.executemany(_CACHE_UPSERT, [(*key, *counts) for key, counts in deltas.items()])

    def record_cache_counts(
        self, deltas: CacheDeltas, *, busy_timeout_ms: int | None = None
    ) -> None:
        """Write buffered cache counts in their own transaction.

        Raises on failure, after rolling back, so the caller keeps them.
        With ``busy_timeout_ms`` (the periodic flush) the write goes through a
        second connection opened with that lock budget, so a DB another process
        holds locked fails fast instead of stalling the event loop; that
        connection is dropped after any failure and reopened on the next use."""
        if not deltas:
            return
        if self._db is None:
            raise sqlite3.ProgrammingError("metrics store is closed")
        with self._lock:
            if busy_timeout_ms is None:
                db = self._db
            else:
                db = self._fast_connection(int(busy_timeout_ms))
            try:
                self._upsert_cache_counts(db, deltas)
                db.commit()
            except Exception:
                try:
                    db.rollback()
                finally:
                    if db is self._fast_db:
                        self._close_fast_db()
                raise

    def _trim_interval(self) -> int:
        """How many inserts one trim is allowed to cover, derived from the cap.

        The trim's cost is its ``COUNT(*)``, a covering-index scan proportional
        to the partition — 0.39 ms at the default 10,000 cap, and it grows with
        ``max_history``. Running it once per interval amortizes that, at the
        price of letting a partition sit above the cap between trims.

        Deriving the interval from the cap keeps that excess proportional (~1%)
        rather than absolute: when every writer of a source uses it, a 100-row
        cap trims on every write and stays exact, while the default cap trims
        once per 64-id bucket. The ceiling bounds the interval where the
        proportion stops mattering, so an enormous cap cannot defer trimming
        further and further.

        The clamped quotient is rounded down to a power of two (1, 2, 4, ...,
        64) so that the buckets of every cap nest: each boundary of a larger
        interval is also a boundary of every smaller one. When writers of one
        source use different caps, a row that crosses a boundary of the
        largest interval therefore trims whichever writer inserts it. Smaller
        boundaries can still be skipped by a writer with a larger interval.
        Unnested intervals of 64 and 63 shared a boundary only every 4,032
        ids, and a crafted order of writes left the source untrimmed between
        them (#1664). The cost is a somewhat shorter interval when the clamped
        quotient is not already a power of two: 8 instead of 10 at a cap of
        1,000, while a cap of 1,600 keeps 16.
        """
        raw = max(1, min(_MAX_TRIM_INTERVAL, self._max_history // 100))
        return 1 << (raw.bit_length() - 1)

    def _previous_row_id(self, source: str, before_id: int) -> int | None:
        """Id of this source's newest row *older than* ``before_id``.

        A seek in ``idx_metrics_source_id``, which covers both columns —
        0.0023 ms against a partition at the 10,000 cap, versus 0.38 ms for the
        ``COUNT(*)`` the trim itself runs. That ratio is what makes the
        scheduling in ``_should_trim`` affordable on every write.

        Keyed on ``id < before_id`` rather than on "the second-newest row",
        which is only the caller's predecessor when nothing else interleaves.
        Two writers that both commit before either asks would otherwise each
        see the same newer row — one of them comparing itself against itself —
        and both skip a crossing they should have taken. Ids are a total order
        and are assigned by the INSERT, so this answer is caller-relative
        whatever the other writers or their clocks do.
        """
        if self._db is None:
            return None
        row = self._db.execute(
            "SELECT MAX(id) FROM proxy_metrics WHERE source = ? AND id < ?",
            (source, before_id),
        ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def _should_trim(self, source: str, row_id: int | None) -> bool:
        """Whether the row just inserted is the one that pays for the trim.

        Fires when this source's rows cross a multiple of ``interval`` — that
        is, when the new row falls in a different ``id // interval`` bucket than
        this source's previous row. Ids come from AUTOINCREMENT, so they advance
        by exactly one per insert *no matter which process wrote it*.

        For a source that starts at or below the cap (see ``_trim`` for
        mixed caps), this bounds **every** source at ``cap + interval`` while
        it is being written, with
        no state to keep: a source can add at most ``interval - 1`` rows inside
        one bucket, and its next row is necessarily in the next bucket and
        trims. Two rules that look equivalent do not hold:

        - A random sample (``random() < 1/interval``) has a geometric tail and
          so no bound at all — 65 straight misses at interval 64 alone would
          have probability ~36%.
        - "Fire when ``id % interval == 0``" silently starves a source whose
          rows never land on a multiple. Reproduced at interval 5 with a source
          taking every 5th insert (ids 1, 6, 11, … — always 1 mod 5): it never
          trimmed, reaching 700 rows against a cap of 500 and still climbing.
          An in-memory watermark fixes that only for a store that writes a
          source more than once, which is exactly what ``mms hook`` — one row
          per subprocess — never does.

        Deriving the schedule from the table instead of from memory is what
        makes the one-shot writer behave like the long-lived one. It is also why
        ``record`` commits the insert and the trim together: a crossing row that
        stayed committed after its own DELETE failed would become the next row's
        predecessor, put it in the same bucket, and silently consume the
        crossing. Rolling both back leaves the next write to cross again.

        ``lastrowid`` is ``None`` only if the INSERT produced no row, in which
        case there is nothing to trim for.
        """
        interval = self._trim_interval()
        if interval <= 1:
            return True
        if row_id is None:
            return False
        previous = self._previous_row_id(source, row_id)
        return previous is None or row_id // interval != previous // interval

    def _trim(self, source: str) -> None:
        """Enforce ``max_history`` per ``source``, scoped to the writer's own.

        The cap used to be table-wide with FIFO eviction, and the two writers
        have wildly different rates: the ``mms hook`` path (``source='hook'``,
        one row per built-in Read/Grep/Glob/Bash call) outpaces proxied MCP
        traffic by orders of magnitude, so hook churn evicted nearly every
        ``'mcp'`` row and starved the ``source='mcp'``-scoped aggregations
        (``get_tool_profiles``, error stats; ``read_compression_summary``
        filters by source only when one is passed) down to a useless sample.
        Trimming within the
        just-written source means a write-triggered trim leaves other sources
        untouched.

        Each trim removes the rows above the ``max_history`` of the store that
        triggers it. The retained-row bounds stated here and in
        ``_should_trim`` assume the source starts at or below the cap.

        Writers of one source can use different values: two hook hosts with
        different environments, or two servers on different configs sharing
        one file. The source is then bounded by the *highest* cap plus the
        largest interval minus one, whatever the order of the writes. Every
        row that crosses a boundary of the largest interval also crosses its
        own writer's (nested, see ``_trim_interval``) and trims to that
        writer's cap, which is at most the highest. The lower caps are not
        enforced: a lower-cap writer trims to its own cap only on the
        crossings it happens to write. This holds only while every writer
        runs the nested schedule; a writer from a release before it (#1664)
        can still miss the others' boundaries.

        ``record`` runs this only on rows that cross an interval boundary (see
        ``_should_trim``) rather than on every write, so a partition can sit
        above the cap in between — by at most ``interval - 1`` further writes
        from that source, not by a fixed number of table inserts, since an
        interleaved source can cross on consecutive writes of its own. The
        statement always removes the *full* excess, so one firing returns the
        partition to the cap rather than converging a row at a time; the
        reconcile pass in ``initialize`` remains exact.

        The residual this leaves: a source that stops being written to keeps
        whatever excess it had at its last insert — at most one interval's
        rows — until a trim applies a cap below its retained count. Nothing removes
        it in a hook-only deployment that never starts a server or ``mms tune``.
        """
        if self._db is None:
            return
        self._trim_source(self._db, source)

    def _trim_statement(self, db: sqlite3.Connection, source: str) -> None:
        """The DELETE alone, leaving the transaction open for the caller.

        Split from ``_trim_source`` so ``record`` can commit it together with
        the insert that triggered it; the reconcile path wants its own commit.
        """
        # The excess is computed INSIDE the DELETE so count-and-delete is one
        # atomic statement: reconciliation runs from every reconciling opener's
        # initialize (the hook opens with ``reconcile_on_init=False``) and the
        # hook opens a short-lived store per call, so two processes can trim
        # the same source concurrently — a pre-computed excess would be stale
        # for the loser and over-delete below the cap. ``max(0, ...)`` matters:
        # a negative LIMIT means "unlimited" in SQLite and would empty the
        # source. When nothing is over cap the statement deletes zero rows.
        db.execute(
            "DELETE FROM proxy_metrics WHERE id IN "
            "(SELECT id FROM proxy_metrics WHERE source = ? "
            "ORDER BY created_at ASC "
            "LIMIT max(0, (SELECT COUNT(*) FROM proxy_metrics WHERE source = ?) - ?))",
            (source, source, self._max_history),
        )

    def _trim_source(self, db: sqlite3.Connection, source: str) -> None:
        self._trim_statement(db, source)
        db.commit()

    def get_tool_profiles(self, since_seconds: float = 86400.0) -> list[dict]:
        """Aggregate per ``(server, tool)`` stats for auto-tuner analysis.

        Returns a list of dicts with keys: ``server``, ``tool``,
        ``call_count``, ``violation_count``, ``avg_ratio``, ``ratio_count``,
        ``p95_original_chars``, ``auto_dominant_strategy``,
        ``auto_dominant_strategy_count``, ``auto_strategy_count``,
        ``error_count``.
        Only non-error rows with ``cleaned_chars > 0`` whose
        ``compression_accounting`` is ``initial_response_v1`` contribute to
        ``avg_ratio``: rows of unknown basis include explicit progressive
        calls that recorded the whole cleaned text as delivered (#1039), a
        ratio that would pass for "the budget always fits". With no such row
        the tool reports ``avg_ratio=None`` and ``ratio_count=0``.
        Structured ``initial_structured_v1`` rows are also intentionally excluded:
        their size counts a serialized MCP envelope (including metadata and the
        text/structured twin), not retained source characters. Mixing that basis
        into the content-retention ratio would mislead the tuner. Structured
        delivery observations remain in ``read_compression_summary``'s separate
        ``structured_delivery`` group.
        ``p95_original_chars`` is approximated by taking the value at the 95th
        percentile rank within each group.

        ``ratio_count`` is the size of that contributing population, counted
        by the same predicate in the same statement as the average itself, so
        a reader can tell how many responses ``avg_ratio`` is over.
        ``call_count`` additionally includes error rows and rows that recorded
        no cleaned length.

        The three ``auto_*`` keys describe one population: the calls whose
        strategy AUTO chose at runtime (``strategy_auto_selected = 1``). They
        are read in one statement so they share a snapshot, and the pair of
        counts therefore yields a well-defined dominance share. Rows that ran
        under a strategy the config already named are excluded, and so are
        rows with no provenance recorded — written before the column existed,
        or by ``mms hook``, which never runs the selector. That exclusion is
        what lets a caller generalize about AUTO's behavior from these counts;
        counting a pinned call would attribute it to a resolution that never
        happened (#933). ``call_count`` includes all of them, plus every error
        path and the success paths that bypass compression entirely.

        Exceptions are responses whose annotated text blocks were kept
        apart instead of compressed (``METADATA_BYPASS_STRATEGY``, #1122), or
        that preserve native upstream structured/non-text payloads
        (``STRUCTURED_BYPASS_STRATEGY``).
        The population every field is read from drops those rows: no compressor or retention
        floor ran on them, so counting them would dilute the violation rate
        and move ``p95_original_chars`` with calls the settings being tuned
        never acted on. A tool that only ever took that path has no profile.

        Within that population the grouping key is the strategy the call
        *started on*: ``compression_strategy`` records what a call ran under,
        and the ratio-guard ladder rewrites it on degradation, so the stored
        label is read up to the first ``→`` (#937), so a tool whose calls
        sometimes degrade is not split across labels and counted as several
        strategies. Every label the proxy itself writes folds to a settable
        ``CompressionStrategy`` value; this method does not enforce that, since
        ``record`` stores whatever string a writer hands it, so a consumer that
        turns ``auto_dominant_strategy`` into config still checks it (the
        tuner's ``SETTABLE_STRATEGIES``).

        Scoped to ``source = 'mcp'``: the tuner adjusts *proxy* compression
        budgets for upstream MCP tools, so native built-in tool rows written by
        ``mms hook`` (``source='hook'``) must not be aggregated here — otherwise
        an unrelated ``builtin/Bash`` row would yield a bogus recommendation.
        """
        if self._db is None:
            return []
        cutoff = time.time() - since_seconds
        with self._lock:
            # ONE statement for every field, so a profile shares one snapshot:
            # the instance lock does not span processes, and ``call_count``, the
            # p95 and the strategy counts used to come from three statements, so
            # a writer landing between them could make them disagree. It also
            # replaces the 2 extra statements per ``(server, tool)`` group, each
            # re-scanning the window — 2.7 s for 200 groups over 10k rows, on the
            # event loop when the ``stm_tuning_recommendations`` tool calls in
            # (#1348).
            #
            # ``base`` is the population every field shares: the window, the
            # ``source = 'mcp'`` scope, and the bypass exclusions.
            #
            # p95: the value at rank ``max(1, floor(0.95 * N))`` within each
            # group in ascending ``original_chars`` order. Rows tied on the value
            # are interchangeable, so the tie order cannot change the result.
            #
            # Strategy: the three ``auto_*`` fields describe one population — the
            # calls AUTO chose a strategy for (``strategy_auto_selected = 1``). It
            # is an equality, not ``IS NOT 0``, so the NULL provenance of a
            # pre-migration row drops out rather than counting as either answer.
            #
            # The key is the label's pre-arrow base, not the label: the
            # ratio-guard ladder rewrites ``compression_strategy`` on
            # degradation, so grouping by the stored value splits one
            # selection across ``hybrid`` and ``hybrid→progressive_fallback``
            # and reads a perfectly consistent tool as inconsistent (#937).
            # An undegraded call records a bare strategy; every site that
            # writes a degradation label spells it ``<base>→<suffix>`` with
            # a single ``CompressionStrategy`` value as the base — the same
            # convention ``get_progressive_degradations`` matches on — so
            # cutting at the first arrow yields what AUTO chose, and leaves
            # an undegraded label untouched. A tie between two strategies goes
            # to the label that sorts LAST: that is what the per-group statement
            # this replaced returned on SQLite's sorter (every one of 765 tied
            # groups measured), now a stated rule rather than an artifact.
            rows = self._db.execute(
                """
                WITH base AS (
                    SELECT server, tool, original_chars, compressed_chars, cleaned_chars,
                           is_error, compression_accounting, ratio_violation,
                           compression_strategy, strategy_auto_selected
                    FROM proxy_metrics
                    WHERE created_at >= ? AND source = 'mcp'
                        AND compression_strategy IS NOT ? AND compression_strategy IS NOT ?
                ),
                agg AS (
                    SELECT
                        server,
                        tool,
                        COUNT(*)                                      AS call_count,
                        SUM(ratio_violation)                          AS violation_count,
                        AVG(
                            CASE WHEN cleaned_chars > 0 AND is_error = 0
                                  AND compression_accounting = 'initial_response_v1'
                                 THEN CAST(compressed_chars AS REAL) / cleaned_chars
                            END
                        )                                             AS avg_ratio,
                        SUM(
                            CASE WHEN cleaned_chars > 0 AND is_error = 0
                                  AND compression_accounting = 'initial_response_v1'
                                 THEN 1 ELSE 0
                            END
                        )                                             AS ratio_count,
                        SUM(is_error)                                 AS error_count
                    FROM base
                    GROUP BY server, tool
                ),
                ranked AS (
                    SELECT server, tool, original_chars,
                           ROW_NUMBER() OVER (
                               PARTITION BY server, tool ORDER BY original_chars
                           ) AS rn,
                           COUNT(*) OVER (PARTITION BY server, tool) AS n
                    FROM base
                ),
                p95 AS (
                    SELECT server, tool, original_chars AS p95_original_chars
                    FROM ranked
                    WHERE rn = MAX(1, CAST(n * 0.95 AS INTEGER))
                ),
                chosen AS (
                    SELECT server, tool,
                           CASE WHEN instr(compression_strategy, '→') > 0
                                THEN substr(compression_strategy, 1,
                                            instr(compression_strategy, '→') - 1)
                                ELSE compression_strategy END AS selected_strategy,
                           COUNT(*) AS selected_count
                    FROM base
                    WHERE compression_strategy IS NOT NULL AND strategy_auto_selected = 1
                    GROUP BY server, tool, selected_strategy
                ),
                dominant AS (
                    SELECT server, tool, selected_strategy, selected_count,
                           SUM(selected_count) OVER (PARTITION BY server, tool) AS auto_count,
                           ROW_NUMBER() OVER (
                               PARTITION BY server, tool
                               ORDER BY selected_count DESC, selected_strategy DESC
                           ) AS rn
                    FROM chosen
                )
                SELECT a.server, a.tool, a.call_count, a.violation_count, a.avg_ratio,
                       a.ratio_count, a.error_count, p.p95_original_chars,
                       d.selected_strategy, d.selected_count, d.auto_count
                FROM agg AS a
                JOIN p95 AS p ON p.server = a.server AND p.tool = a.tool
                LEFT JOIN dominant AS d
                    ON d.server = a.server AND d.tool = a.tool AND d.rn = 1
                ORDER BY a.server, a.tool
                """,
                (cutoff, METADATA_BYPASS_STRATEGY, STRUCTURED_BYPASS_STRATEGY),
            ).fetchall()

        return [
            {
                "server": server,
                "tool": tool,
                "call_count": call_count,
                "violation_count": violation_count or 0,
                "avg_ratio": round(avg_ratio, 4) if avg_ratio is not None else None,
                "ratio_count": ratio_count or 0,
                "p95_original_chars": p95,
                "auto_dominant_strategy": strategy,
                "auto_dominant_strategy_count": strategy_count or 0,
                "auto_strategy_count": auto_count or 0,
                "error_count": error_count or 0,
            }
            for (
                server,
                tool,
                call_count,
                violation_count,
                avg_ratio,
                ratio_count,
                error_count,
                p95,
                strategy,
                strategy_count,
                auto_count,
            ) in rows
        ]

    def get_progressive_degradations(
        self, since_seconds: float = 86400.0, tool: str | None = None
    ) -> dict:
        """Count progressive-delivery primary-store degradations in the window.

        A row whose ``compression_strategy`` ends in ``→passthrough_on_error``
        records the proxy degrading a failed primary ``PROGRESSIVE`` store to an
        uncached passthrough of the cleaned content — truncated to fit in
        structured delivery when it would not (see ``ProxyManager``). The
        ``passthrough_on_error`` suffix is unique to this family, so a
        ``LIKE '%passthrough_on_error'`` match never collides with the other
        ``X→Y_fallback`` strategy labels (e.g. ``timeout_fallback``).

        Returns ``{"total": int, "by_server_tool": [{"server", "tool",
        "count"}, ...]}`` (breakdown sorted by count desc) so an operator can
        answer "is progressive delivery frequently degrading because the
        backing store is failing, and on which server/tool?".
        """
        empty: dict = {"total": 0, "by_server_tool": []}
        if self._db is None:
            return empty
        if tool is not None and has_lone_surrogate(tool):
            return empty
        cutoff = time.time() - since_seconds
        # ``source = 'mcp'``: progressive delivery is a proxy-only path; native
        # built-in (``source='hook'``) rows never carry this strategy, but scope
        # explicitly so the count can't drift if that ever changes.
        where = (
            "created_at >= ? AND source = 'mcp' "
            "AND compression_strategy LIKE '%passthrough_on_error'"
        )
        params: list = [cutoff]
        if tool is not None:
            where += " AND tool = ?"
            params.append(tool)
        with self._lock:
            total = self._db.execute(
                f"SELECT COUNT(*) FROM proxy_metrics WHERE {where}", params
            ).fetchone()[0]
            rows = self._db.execute(
                f"SELECT server, tool, COUNT(*) AS n FROM proxy_metrics WHERE {where} "
                "GROUP BY server, tool ORDER BY n DESC, server ASC, tool ASC",
                params,
            ).fetchall()
        return {
            "total": total,
            "by_server_tool": [{"server": r[0], "tool": r[1], "count": r[2]} for r in rows],
        }

    def get_tool_error_stats(
        self, since_seconds: float, error_categories: tuple[str, ...]
    ) -> dict[tuple[str, str], tuple[int, int]]:
        """Per ``(server, tool)``: ``(call_count, matching_error_count)``.

        Counts rows inside the look-back window; an error row contributes to
        ``matching_error_count`` only when its ``error_category`` is in
        *error_categories* — the tool-exposure health filter (#465) passes
        the upstream-attributable categories so a proxy-internal pipeline
        failure never counts against the upstream tool. An empty category
        tuple therefore yields zero matching errors (calls still counted).
        ``tool`` keys are raw upstream names, matching ``record()``.
        """
        if self._db is None:
            return {}
        cutoff = time.time() - since_seconds
        placeholders = ",".join("?" for _ in error_categories) or "NULL"
        with self._lock:
            # ``source = 'mcp'``: the exposure health filter (#465) gauges
            # upstream tool health; native built-in (``source='hook'``) rows must
            # not enter the per-(server, tool) call/error counts.
            rows = self._db.execute(
                "SELECT server, tool, COUNT(*), "
                "SUM(CASE WHEN is_error = 1 AND error_category IN "
                f"({placeholders}) THEN 1 ELSE 0 END) "
                "FROM proxy_metrics WHERE created_at >= ? AND source = 'mcp' "
                "GROUP BY server, tool",
                (*error_categories, cutoff),
            ).fetchall()
        return {(r[0], r[1]): (r[2], r[3] or 0) for r in rows}

    def get_history(self, limit: int = 100) -> list[dict]:
        if self._db is None:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT server, tool, original_chars, compressed_chars, cleaned_chars, created_at "
                "FROM proxy_metrics ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "server": r[0],
                "tool": r[1],
                "original_chars": r[2],
                "compressed_chars": r[3],
                "cleaned_chars": r[4],
                "created_at": r[5],
            }
            for r in rows
        ]

    def lookup_recent_trace_id(
        self,
        server: str,
        tool: str,
        within_seconds: float,
    ) -> str | None:
        """Return the ``trace_id`` of the freshest ``(server, tool)`` row
        recorded within the last ``within_seconds`` seconds, or ``None``
        if the store is closed or nothing matches.

        Best-effort correlation helper used by ``stm_compression_feedback``
        when the caller omits an explicit ``trace_id``. The window should
        stay narrow enough (see ``TRACE_LOOKUP_WINDOW_SECONDS`` in
        ``compression_feedback_store``) that we don't attach a feedback
        report to an unrelated historical call with the same ``(server,
        tool)`` pair.
        """
        if self._db is None:
            return None
        try:
            require_utf8_identifier(server, "server")
            require_utf8_identifier(tool, "tool")
        except ValueError:
            return None
        cutoff = time.time() - within_seconds
        with self._lock:
            row = self._db.execute(
                "SELECT trace_id FROM proxy_metrics "
                "WHERE server = ? AND tool = ? AND created_at >= ? "
                "AND trace_id IS NOT NULL "
                "ORDER BY created_at DESC LIMIT 1",
                (server, tool, cutoff),
            ).fetchone()
        return row[0] if row else None
