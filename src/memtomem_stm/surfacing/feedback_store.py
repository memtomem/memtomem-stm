"""SQLite persistence for surfacing events and feedback."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TypedDict, TypeGuard, get_args

from memtomem_stm.proxy.metrics_store import _decoded, _finite_float, _lost_count
from memtomem_stm.proxy.progressive_reads_store import _finite_total_or_null, _null_aware
from memtomem_stm.surfacing.grams import (
    KEY_BYTES,
    ancestor_keys,
    basename_key,
    keyed_hash,
    path_key,
    snippet_grams,
)
from memtomem_stm.surfacing.observability import SkipReason
from memtomem_stm.utils.json_out import (
    escape_lone_surrogates,
    has_lone_surrogate,
    require_utf8_identifier,
)
from memtomem_stm.utils.sqlite_private import ensure_private_db_files
from memtomem_stm.utils.redact import exception_summary
from memtomem_stm.utils.sqlite_tuning import tune_connection

logger = logging.getLogger(__name__)

# Canonical UX order: strong positive → weak positive → negative →
# "I already had this". The formatter renders these in the same order
# in the agent-facing rating spec, so the validator and the agent-visible
# hint cannot drift (#350). ``partially_helpful`` (#353 part 2) sits
# between ``helpful`` and the two negatives so the hint reads as a
# strength gradient — agents pick the closest band rather than
# defaulting to ``helpful`` when the memory only gave context.
# Defined here, beside the table it describes, so the readers below can fold
# what is not one of them (re-exported by ``surfacing.feedback``).
VALID_RATINGS: tuple[str, ...] = (
    "helpful",
    "partially_helpful",
    "not_relevant",
    "already_known",
)

_NEGATIVE_FEEDBACK_RATINGS = ("not_relevant", "already_known")

_GATE_DECISIONS: frozenset[str] = frozenset(
    {
        "surfaced",
        "held_out",
        "empty_render",
        *(f"skip:{reason}" for reason in get_args(SkipReason) if reason != "empty_render"),
    }
)
"""Every ``gate_decision`` STM writes, except ``error:<exception type>``."""

_UNRECOGNIZED = "other"
"""The key a stored rating or gate decision outside STM's vocabulary is counted
under. Neither vocabulary contains it."""


def _known_rating(value: object) -> TypeGuard[str]:
    return value in VALID_RATINGS


def _known_gate_decision(value: object) -> TypeGuard[str]:
    if value in _GATE_DECISIONS:
        return True
    # ``error:<type name>``: the engine labels an unexpected exception by its
    # class name, which the probe errors render too (``exception_summary``).
    # ASCII only: a non-ASCII class name is folded, its count kept.
    if not isinstance(value, str) or not value.startswith("error:"):
        return False
    name = value.removeprefix("error:")
    return name.isascii() and name.isidentifier()


def _fold_unrecognized(
    rows: Iterable[tuple[object, int]], known: Callable[[object], TypeGuard[str]]
) -> dict[str, int]:
    """Counts keyed by stored value, with every value *known* rejects summed
    under ``other``, so a foreign or corrupted file's text is not shown (#1091).
    Totals are unchanged."""
    counts: dict[str, int] = {}
    for value, count in rows:
        key = value if known(value) else _UNRECOGNIZED
        counts[key] = counts.get(key, 0) + int(count)
    return counts


_FAULT_SUMMARY_WINDOW_DAYS = 7
"""Lookback window for the fault counters in ``read_surfacing_summary``,
counted in whole UTC calendar days (today plus the prior
``_FAULT_SUMMARY_WINDOW_DAYS - 1``). Recent-window rather than all-time:
the counters answer "is surfacing degraded *now*", and a long-fixed
incident from months ago shouldn't keep the stats output warning forever.

Calendar-day, not a rolling ``now - 7*86400`` cutoff: ``surfacing_faults``
is aggregated one row per ``(day, server, tool, kind)``, so the finest
honest filter granularity is the ``day`` column. A sub-day rolling cutoff
on ``last_at`` would pass a boundary day's whole ``count`` — including
faults from earlier that day that predate the cutoff — and over-report the
window it advertises. Filtering on ``day`` keeps the count exact for the
stored granularity at the cost of naming the window in calendar days."""

_HASHED_QUERY_RE = re.compile(r"(?:hmac-)?sha256:[0-9a-f]{16}")
"""Exact shape of the opaque ID written under
``SurfacingConfig.persist_query_text=False`` (#352 part 3): the literal
prefix ``hmac-sha256:`` followed by 16 lowercase hex chars (28 chars total),
or, on a row written before the digest was keyed (#1381), ``sha256:`` and 16
hex chars (23 chars). Prefix-only matching would misclassify legitimate raw queries that
happen to start with ``sha256:`` — e.g. a user-typed checksum search —
and bypass the 80-char preview clip, leaking unbounded user-derived
text. ``re.fullmatch`` against this pattern is the gate."""


def _load_safe_memory_ids(raw: object) -> list[str]:
    """Decode identity-bearing JSON without rewriting legacy bad IDs."""
    if not isinstance(raw, (str, bytes, bytearray)):
        return []
    try:
        values = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, str) and not has_lone_surrogate(value)]


def _load_numeric_scores(raw: object) -> list[int | float]:
    """Decode only the numeric score leaves this store can safely expose."""
    if not isinstance(raw, (str, bytes, bytearray)):
        return []
    try:
        values = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(values, list):
        return []
    return [
        value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS surfacing_events (
    id          TEXT    PRIMARY KEY,
    server      TEXT    NOT NULL,
    tool        TEXT    NOT NULL,
    query       TEXT,
    memory_ids  TEXT    NOT NULL,
    scores      TEXT    NOT NULL,
    created_at  REAL    NOT NULL,
    -- Core-reported scale of the ``scores`` values (#1781): 'rrf', 'bm25',
    -- 'dense', 'none', 'rerank', or NULL when the core did not name one
    -- (pre-#1781 cores, compact format, compose bundles).
    score_scale TEXT
);

CREATE TABLE IF NOT EXISTS surfacing_feedback (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    surfacing_id    TEXT    NOT NULL REFERENCES surfacing_events(id),
    memory_id       TEXT,
    rating          TEXT    NOT NULL,
    created_at      REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_memories (
    memory_id       TEXT    PRIMARY KEY,
    first_seen_at   REAL    NOT NULL,
    last_seen_at    REAL    NOT NULL,
    seen_count      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS auto_tune_adjustments (
    tool        TEXT    PRIMARY KEY,
    min_score   REAL    NOT NULL,
    updated_at  REAL    NOT NULL
);

-- Durable per-day fault counters for the surfacing pipeline. The in-memory
-- ``SurfacingObservability`` counters die with the process (and the daemon
-- idle-exits routinely), so ``mms stats`` — which reads on-disk stores only —
-- could not distinguish "surfacing intentionally quiet" from "surfacing dead
-- on LTM timeouts / open breaker". Day-aggregated upserts keep cardinality
-- bounded: one row per (day, server, tool, kind).
CREATE TABLE IF NOT EXISTS surfacing_faults (
    day         TEXT    NOT NULL,
    server      TEXT    NOT NULL,
    tool        TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    last_at     REAL    NOT NULL,
    last_recovered_at REAL,
    PRIMARY KEY (day, server, tool, kind)
);

-- Install-scoped key/value facts. Holds the random per-install HMAC key that
-- ``surfacing_memory_paths`` hashes under (``grams``); a private table rather
-- than ``PRAGMA user_version`` because the compression feedback store shares
-- this file.
CREATE TABLE IF NOT EXISTS stm_meta (
    name    TEXT    PRIMARY KEY,
    value   BLOB    NOT NULL
);

-- One row per delivered, non-pinned memory of a surfacing event: keyed hashes
-- of its source path and of its rendered preview's word 4-grams, so a later
-- offline reader can tell whether the agent went on to use that file or text
-- without the path or text ever being stored. ``eligible`` is fixed from the
-- render-time path string (absolute, not an adapter sentinel). The path is
-- keyed lexically only — never resolved through the filesystem, so a stalled
-- mount cannot hold the store worker and a later move or delete changes
-- nothing. Written in the
-- same transaction as its ``surfacing_events`` row; deleted with it by the
-- stats-retention sweep (no FK enforcement, manual cascade).
CREATE TABLE IF NOT EXISTS surfacing_memory_paths (
    surfacing_id        TEXT    NOT NULL,
    memory_id           TEXT    NOT NULL,
    eligible            INTEGER NOT NULL,
    path_hash_lexical   TEXT,
    dir_hashes          TEXT,
    basename_hash       TEXT,
    snippet_grams       TEXT    NOT NULL,
    PRIMARY KEY (surfacing_id, memory_id)
);

-- One row per call that entered surfacing, including the calls it declined:
-- the denominator the event table cannot give. Written fire-and-forget at the
-- end of the call, so a row can be lost to a full write queue; the durable
-- record of a delivery is still its ``surfacing_events`` row.
--   gate_decision  ``surfaced``, ``held_out``, ``skip:<reason>``,
--                  ``empty_render`` or ``error:<kind>``
--   surfacing_id   the event this call minted and tried to write, when it got
--                  that far; the event row can be missing (write failed)
--   arg_shape_json counts about the arguments, never keys or values
--                  (``arg_shape``)
--   response_len   the response size the ``min_response_chars`` gate judged
--   query_digest   ``hmac-sha256:`` + 16 hex of the extracted query, keyed
--                  under the ``stm_meta`` key (older rows: ``sha256:``), a
--                  sensitive one included; NULL before extraction
-- ``host_session_id`` is the hook host's session id; NULL on the proxy path.
-- ``arm`` / ``holdout_rate`` (added columns, ``_OPPORTUNITIES_ADDED_COLUMNS``)
-- are set only on a call where a holdout draw happened; such a row is never
-- sampled out.
-- Deleted by its own ``created_at`` in the stats-retention sweep.
CREATE TABLE IF NOT EXISTS surfacing_opportunities (
    id              TEXT    PRIMARY KEY,
    host_session_id TEXT,
    server          TEXT    NOT NULL,
    tool            TEXT    NOT NULL,
    arg_shape_json  TEXT    NOT NULL,
    response_len    INTEGER NOT NULL,
    query_digest    TEXT,
    gate_decision   TEXT    NOT NULL,
    surfacing_id    TEXT,
    score_scale     TEXT,
    created_at      REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedback_surfacing ON surfacing_feedback(surfacing_id);
CREATE INDEX IF NOT EXISTS idx_feedback_memory_rating ON surfacing_feedback(memory_id, rating);
CREATE INDEX IF NOT EXISTS idx_events_tool ON surfacing_events(tool);
-- #584: the stats-retention delete and get_stats both filter/order on
-- created_at; without this index each is a full scan on a large history.
CREATE INDEX IF NOT EXISTS idx_events_created ON surfacing_events(created_at);
CREATE INDEX IF NOT EXISTS idx_seen_last ON seen_memories(last_seen_at);
CREATE INDEX IF NOT EXISTS idx_opportunities_created ON surfacing_opportunities(created_at);
"""

_REQUIRED_TABLES = tuple(
    re.findall(r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", _SCHEMA)
)

# ── All-time rollup (#1650, after #1316) ───────────────────────────────────
#
# ``delete_events_older_than`` purges events, their feedback and the
# opportunity log by age, in this version and in every older one since #584.
# ``surfacing_rollup`` holds the rows that have LEFT those tables: one AFTER
# DELETE trigger per table folds each deleted row into a ``(kind, tool_known,
# tool, value)`` bucket, and an all-time figure is the buckets plus the rows
# still retained. This is ``progressive_reads_store``'s rollup (#1328) keyed by
# what ``read_surfacing_summary`` counts: every figure it reports is a count
# grouped by tool and by one value (the event's arm, the gate decision, the
# rating), so the buckets merge with the retained rows exactly. No day column:
# the reader has no time filter.
#
# - ``event``: ``value`` is ``shown`` (arm NULL or ``shown``) or ``withheld``,
#   the reader's two totals; an event with any other arm counts in neither and
#   is not rolled up (the trigger's ``WHEN``).
# - ``opportunity``: the raw ``gate_decision``; ``rating``: the raw rating,
#   attributed to the tool of its event. Unrecognized values are folded to
#   ``other`` at read time, after the merge.
# - ``tool_known = 0`` (``tool = ''``) is a row with no tool: a NULL tool, or a
#   rating whose event is already gone. It counts unfiltered and never matches
#   a ``--tool`` filter nor counts as a distinct tool, which is what the
#   retained queries do with a NULL tool or a failed join. STM's purge deletes
#   feedback BEFORE its event in every version that purges events, so a rating
#   is attributed when STM purges it; an outside delete of the event first
#   leaves its ratings unattributed, as the retained join already does from
#   that moment.
#
# The triggers live in the file, so a purge by an older STM build still feeds
# the rollup, and they must be unable to fail (a failure fails the purge): the
# rollup's key columns are always set (``COALESCE`` / ``CASE``), its counters
# are nullable, and ``min_created_at`` takes a timestamp only when it is a
# finite number. Contract: ANY delete from the three tables is rolled up, so
# to reset the history delete from them first and then from
# ``surfacing_rollup``, in one ``BEGIN IMMEDIATE`` transaction. Never ``DROP``
# the rollup table while the triggers exist: every purge on every binary would
# fail with "no such table".
#
# ``surfacing_rollup_meta`` holds the same three markers as #1328: when the
# rollup was installed, how many rows had already been purged then, and from
# when the history is known complete. Event and opportunity ids are not
# AUTOINCREMENT, so the loss cannot be counted: it is ``0`` only when the file
# carried no surfacing table at all before this installation (nothing can
# have been purged), and ``unknown`` otherwise. The rollup is whole only when
# the meta table, the rollup table and the three triggers — exactly as this
# version creates them, compared by their stored SQL — and the markers are
# present, valid and consistent. Anything less is repaired: the triggers are
# re-created, a table carrying the name but not this version's SQL is renamed
# aside, the loss becomes unknown and the "complete from" boundary moves to
# now. Not detected: outside edits that leave the named objects' SQL intact
# (an extra index or trigger on these tables, edited rows, markers rewritten
# consistently), a view created under one of the table names, an unrelated
# trigger or table that takes another rollup object's name (a trigger named
# ``surfacing_rollup`` makes the repair fail and the store refuse to open),
# a source table renamed to another case (the summary then reads it as
# missing), and a pre-#352 file being upgraded by an older build racing this
# one.
#
# Changing a trigger body later needs a new name (the ``_v1`` suffix) plus a
# DROP of the old one: ``CREATE TRIGGER IF NOT EXISTS`` keeps an existing one.

_ROLLUP_META_TABLE = "surfacing_rollup_meta"
_ROLLUP_TABLE = "surfacing_rollup"
_ROLLUP_EVENTS_TRIGGER = "surfacing_rollup_events_v1"
_ROLLUP_OPPORTUNITIES_TRIGGER = "surfacing_rollup_opportunities_v1"
_ROLLUP_FEEDBACK_TRIGGER = "surfacing_rollup_feedback_v1"
_ROLLUP_TRIGGERS = (
    _ROLLUP_EVENTS_TRIGGER,
    _ROLLUP_OPPORTUNITIES_TRIGGER,
    _ROLLUP_FEEDBACK_TRIGGER,
)
_ROLLUP_INSTALLED_KEY = "rollup_installed_at"
_ROLLUP_LOST_KEY = "rollup_rows_lost_before_install"
_ROLLUP_COMPLETE_FROM_KEY = "rollup_complete_from"
_ROLLUP_LOST_UNKNOWN = "unknown"
_ROLLUP_MARKER_KEYS = (_ROLLUP_INSTALLED_KEY, _ROLLUP_LOST_KEY, _ROLLUP_COMPLETE_FROM_KEY)

_ROLLUP_META_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {_ROLLUP_META_TABLE} "
    "(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID"
)
_ROLLUP_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {_ROLLUP_TABLE} (\n"
    "    kind TEXT NOT NULL,\n"
    "    tool_known INTEGER NOT NULL,\n"
    "    tool TEXT NOT NULL,\n"
    "    value TEXT NOT NULL,\n"
    # Nullable on purpose — see the notes above.
    "    count INTEGER DEFAULT 0,\n"
    "    min_created_at REAL,\n"
    "    PRIMARY KEY (kind, tool_known, tool, value)\n"
    ") WITHOUT ROWID"
)


def _rollup_upsert(kind: str, tool_expr: str, value_expr: str, created_expr: str) -> str:
    """The trigger statement folding one deleted row into its bucket."""
    return (
        f"INSERT INTO {_ROLLUP_TABLE} (kind, tool_known, tool, value, count, min_created_at) "
        f"VALUES ('{kind}', CASE WHEN {tool_expr} IS NULL THEN 0 ELSE 1 END, "
        f"COALESCE({tool_expr}, ''), {value_expr}, 1, {_finite_total_or_null(created_expr)}) "
        "ON CONFLICT (kind, tool_known, tool, value) DO UPDATE SET "
        f"count = COALESCE(count, 0) + 1, {_null_aware('min_created_at', 'min')};"
    )


def _rollup_trigger_ddls() -> dict[str, str]:
    # The rating's tool is read from its event, which STM's purge still holds
    # when the feedback row goes (see the notes above).
    rating_tool = "(SELECT tool FROM surfacing_events WHERE id = OLD.surfacing_id)"
    return {
        _ROLLUP_EVENTS_TRIGGER: (
            f"CREATE TRIGGER IF NOT EXISTS {_ROLLUP_EVENTS_TRIGGER} "
            "AFTER DELETE ON surfacing_events FOR EACH ROW "
            "WHEN OLD.arm IS NULL OR OLD.arm = 'shown' OR OLD.arm = 'withheld' BEGIN "
            + _rollup_upsert(
                "event",
                "OLD.tool",
                "CASE WHEN OLD.arm = 'withheld' THEN 'withheld' ELSE 'shown' END",
                "OLD.created_at",
            )
            + " END"
        ),
        _ROLLUP_OPPORTUNITIES_TRIGGER: (
            f"CREATE TRIGGER IF NOT EXISTS {_ROLLUP_OPPORTUNITIES_TRIGGER} "
            "AFTER DELETE ON surfacing_opportunities FOR EACH ROW BEGIN "
            + _rollup_upsert(
                "opportunity", "OLD.tool", "COALESCE(OLD.gate_decision, '')", "OLD.created_at"
            )
            + " END"
        ),
        _ROLLUP_FEEDBACK_TRIGGER: (
            f"CREATE TRIGGER IF NOT EXISTS {_ROLLUP_FEEDBACK_TRIGGER} "
            "AFTER DELETE ON surfacing_feedback FOR EACH ROW BEGIN "
            + _rollup_upsert("rating", rating_tool, "COALESCE(OLD.rating, '')", "OLD.created_at")
            + " END"
        ),
    }


_ROLLUP_TRIGGER_DDLS = _rollup_trigger_ddls()
# What SQLite keeps in ``sqlite_master.sql``: the statement as written, minus
# ``IF NOT EXISTS``.
_ROLLUP_EXPECTED_SQL = {
    _ROLLUP_META_TABLE: _ROLLUP_META_CREATE.replace(
        "CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1
    ),
    _ROLLUP_TABLE: _ROLLUP_CREATE.replace("CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1),
    **{
        name: ddl.replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1)
        for name, ddl in _ROLLUP_TRIGGER_DDLS.items()
    },
}


def _rollup_marker_valid(key: str, value: object) -> bool:
    if key == _ROLLUP_LOST_KEY:
        # The only two values the installer writes: a count is never known.
        return value in ("0", _ROLLUP_LOST_UNKNOWN)
    return _finite_float(value) is not None


def _surfacing_rollup_state(
    db: sqlite3.Connection,
) -> tuple[set[str], dict[str, object], set[str]]:
    """``(objects, markers, foreign)`` for the rollup's tables, triggers and markers.

    An object counts only when its stored SQL is exactly what
    :func:`_install_surfacing_rollup` creates; ``foreign`` names the ones that
    carry the name but are not this version's (renaming a source table also
    rewrites its trigger, so that lands here too). Markers are read from this
    version's meta table only, with ``text_factory = bytes`` so a value that is
    not valid UTF-8 reads as invalid rather than failing the read.

    SQLite matches these names without regard to ASCII case, so a table
    renamed to ``SURFACING_ROLLUP`` still occupies the rollup's name: names
    are compared lowercased, and renaming rewrites the stored SQL, so such an
    object lands in ``foreign``.
    """
    names = tuple(_ROLLUP_EXPECTED_SQL)
    placeholders = ", ".join("?" for _ in names)
    objects: set[str] = set()
    foreign: set[str] = set()
    for name, sql in db.execute(
        f"SELECT lower(name), sql FROM sqlite_master WHERE type IN ('table', 'trigger') "
        f"AND lower(name) IN ({placeholders})",
        names,
    ):
        name = str(name)
        if sql == _ROLLUP_EXPECTED_SQL[name]:
            objects.add(name)
        else:
            foreign.add(name)
    markers: dict[str, object] = {}
    if _ROLLUP_META_TABLE in objects:
        previous = db.text_factory
        db.text_factory = bytes
        try:
            rows = db.execute(
                f"SELECT key, value FROM {_ROLLUP_META_TABLE} WHERE key IN (?, ?, ?)",
                _ROLLUP_MARKER_KEYS,
            ).fetchall()
        finally:
            db.text_factory = previous
        markers = {str(_decoded(key)): _decoded(value) for key, value in rows}
    return objects, markers, foreign


def _surfacing_rollup_whole(objects: set[str], markers: dict[str, object]) -> bool:
    """Whether every object and marker is there, valid and consistent.

    A recorded loss count is written only by a first installation, which
    writes one timestamp as both the installation time and the start of the
    complete history; any other pairing was not written by STM.
    """
    if not set(_ROLLUP_EXPECTED_SQL) <= objects:
        return False
    if not all(_rollup_marker_valid(key, markers.get(key)) for key in _ROLLUP_MARKER_KEYS):
        return False
    if _lost_count(markers.get(_ROLLUP_LOST_KEY)) is not None:
        return markers.get(_ROLLUP_INSTALLED_KEY) == markers.get(_ROLLUP_COMPLETE_FROM_KEY)
    return True


def _install_surfacing_rollup(db: sqlite3.Connection, *, fresh_file: bool) -> None:
    """Create or repair the rollup inside :func:`_migrate`'s ``BEGIN IMMEDIATE``.

    *fresh_file* is whether the file carried none of ``_SCHEMA``'s tables when
    the migration began. Three cases, by what is already there:

    - nothing of the rollup: a first installation. The loss is ``0`` on a fresh
      file and unknown otherwise; the history is complete from now.
    - everything, valid: nothing to do.
    - anything in between: the loss becomes unknown and the history is
      complete only from now; a valid installation time is kept. The triggers
      are dropped first — renaming a table they write into would rewrite them —
      and a table that is not this version's is renamed aside
      (``<name>_replaced_<ms>``), its rows kept but no longer read.
    """
    objects, markers, foreign = _surfacing_rollup_state(db)
    if _surfacing_rollup_whole(objects, markers):
        return
    now = str(time.time())
    trace = bool(objects or markers or foreign)
    for trigger in _ROLLUP_TRIGGERS:
        db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    stamp = int(time.time() * 1000)
    for table in (_ROLLUP_TABLE, _ROLLUP_META_TABLE):
        if table in foreign:
            db.execute(f"ALTER TABLE {table} RENAME TO {table}_replaced_{stamp}")
    lost_value = "0" if fresh_file and not trace else _ROLLUP_LOST_UNKNOWN
    db.execute(_ROLLUP_META_CREATE)
    db.execute(_ROLLUP_CREATE)
    for ddl in _ROLLUP_TRIGGER_DDLS.values():
        db.execute(ddl)
    installed = markers.get(_ROLLUP_INSTALLED_KEY)
    values = {
        _ROLLUP_INSTALLED_KEY: str(installed) if _finite_float(installed) is not None else now,
        _ROLLUP_LOST_KEY: lost_value,
        _ROLLUP_COMPLETE_FROM_KEY: now,
    }
    db.executemany(
        f"INSERT INTO {_ROLLUP_META_TABLE} (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        list(values.items()),
    )


# Fault kinds accepted by ``record_fault``. Mirrors the degraded-dependency
# subset of the in-memory observability taxonomy: ``FAULT_SKIP_REASONS``
# (``memtomem_stm.surfacing.observability``) plus the two error outcomes.
# Healthy skips (cooldown, thresholds, no-results) stay in-memory only —
# persisting them would add per-call write traffic for signals that carry
# no "surfacing is broken" information.
FAULT_KINDS: frozenset[str] = frozenset(
    {
        "error_timeout",
        "error_other",
        "circuit_open",
        "ltm_draining",
        "ltm_unavailable",
        "ltm_call_failed",
        "ltm_parse_empty",
    }
)

DIAGNOSTIC_KINDS: frozenset[str] = frozenset(
    {
        "score_ceiling_below_min",
        "score_scale_mismatch",
    }
)
"""Advisory signals stored in ``surfacing_faults`` for schema reuse.

They are partitioned from real degraded-dependency faults at read time so the
CLI never describes a healthy-but-miscalibrated search as a timeout/failure.

``score_ceiling_below_min`` is the streak heuristic (five consecutive
non-empty searches under the threshold, scale unknown);
``score_scale_mismatch`` is its definitive tier — the core NAMED a non-RRF
``score_scale`` (#1781) while the ceiling sat below the RRF-scale
``min_score``, so it fires on first observation without streak evidence.
"""


def _relax_surfacing_events_query_notnull(db: sqlite3.Connection) -> None:
    """Migrate the legacy NOT NULL constraint off ``surfacing_events.query``.

    Pre-#352 schemas declared ``query TEXT NOT NULL`` because the column
    was assumed to be load-bearing for stats. The #352-part-2 retention
    workflow needs to clear the column on rows older than the retention
    window while keeping the row itself for aggregate counts — UPDATE-to-
    NULL is rejected by the legacy NOT NULL, so the constraint has to
    come off on existing DBs too. SQLite ``ALTER TABLE`` cannot relax a
    column-level constraint in place; the standard recipe is to recreate
    the table without it and copy rows over.

    No-op when ``surfacing_events.query`` is already nullable (fresh DBs
    created from the current ``_SCHEMA`` definition).

    Runs inside the caller's transaction (:func:`_migrate`), which holds the
    write lock across this check AND the rebuild. Checking first and locking
    afterwards let two initializers both decide to rebuild, and the second
    rebuild — copying only the hardcoded pre-#352 columns below — dropped
    whatever columns the first had added since.
    """
    row = db.execute(
        "SELECT \"notnull\" FROM pragma_table_info('surfacing_events') WHERE name = 'query'"
    ).fetchone()
    if row is None or row[0] == 0:
        # column missing (fresh CREATE just ran with the relaxed schema, or
        # the table genuinely doesn't have a `query` column on some future
        # variant) — nothing to migrate.
        return
    # The rollup's feedback trigger names ``surfacing_events``, so SQLite would
    # refuse the rename below while the table is gone. A file mixing a legacy
    # event table with rollup triggers dropped them here; the installer that
    # runs next sees them missing and repairs with the loss unknown (#1650).
    for trigger in _ROLLUP_TRIGGERS:
        db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    for statement in (
        """
        CREATE TABLE surfacing_events__migrate_352 (
            id          TEXT    PRIMARY KEY,
            server      TEXT    NOT NULL,
            tool        TEXT    NOT NULL,
            query       TEXT,
            memory_ids  TEXT    NOT NULL,
            scores      TEXT    NOT NULL,
            created_at  REAL    NOT NULL
        )
        """,
        """
        INSERT INTO surfacing_events__migrate_352
            (id, server, tool, query, memory_ids, scores, created_at)
        SELECT id, server, tool, query, memory_ids, scores, created_at
        FROM surfacing_events
        """,
        "DROP TABLE surfacing_events",
        "ALTER TABLE surfacing_events__migrate_352 RENAME TO surfacing_events",
        "CREATE INDEX IF NOT EXISTS idx_events_tool ON surfacing_events(tool)",
        # Recreate the #584 created_at index too: DROP TABLE above dropped the
        # one _SCHEMA created, and _SCHEMA does not run again after this.
        "CREATE INDEX IF NOT EXISTS idx_events_created ON surfacing_events(created_at)",
    ):
        db.execute(statement)
    logger.info("Migrated surfacing_events: relaxed NOT NULL on query column (#352 part 2)")


def _add_missing_columns(
    db: sqlite3.Connection, table: str, columns: tuple[tuple[str, str], ...]
) -> None:
    """Add each ``(name, type)`` column *table* lacks, inside the caller's transaction."""
    present = {str(row[1]) for row in db.execute(f"PRAGMA table_info('{table}')").fetchall()}
    if not present:
        return
    for name, sql_type in columns:
        if name not in present:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")


_EVENTS_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    # Core-reported score-scale label (#1781).
    ("score_scale", "TEXT"),
    # Collection-time facts about the delivery (see ``EventProvenance``).
    ("injected_chars", "INTEGER"),
    ("tool_use_id", "TEXT"),
    ("host_session_id", "TEXT"),
    ("host_agent_id", "TEXT"),
    ("id_advertised", "INTEGER"),
    ("header_digest", "TEXT"),
    # Holdout assignment: ``shown`` / ``withheld``, NULL when no draw happened,
    # and the (clamped) rate the draw used.
    ("arm", "TEXT"),
    ("holdout_rate", "REAL"),
)
"""Columns added to ``surfacing_events`` after its first release, in order.

Ordering against the relax migration is load-bearing: that migration recreates
``surfacing_events`` from a hardcoded pre-#352 column list, so these are added
AFTER it in :func:`_migrate` — a column added before it would be silently
dropped on legacy NOT-NULL databases."""

_OPPORTUNITIES_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("arm", "TEXT"),
    ("holdout_rate", "REAL"),
)
"""Columns added to ``surfacing_opportunities`` after its first release."""

_SHOWN_EVENT = "(arm IS NULL OR arm = 'shown')"
"""Events that count as surfacings: a ``withheld`` row reached no one."""


def _schema_statements(script: str) -> Iterator[str]:
    """Split a DDL script into statements that can run inside one transaction.

    ``executescript`` commits any open transaction before it runs, so the
    schema cannot go through it while :func:`_migrate` holds the write lock.
    """
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""
    if any(line.strip() and not line.strip().startswith("--") for line in buffer.splitlines()):
        raise ValueError("unterminated statement in surfacing feedback schema")


_HMAC_KEY_NAME = "hmac_key"


def _migrate(db: sqlite3.Connection) -> None:
    """Create and upgrade the schema, and mint the HMAC key, under one lock.

    Everything runs in a single ``BEGIN IMMEDIATE`` transaction: the daemon and
    the proxy server can initialize the same file at the same moment, and every
    step here is check-then-act (is the column there? is the table legacy? is
    there a key?). Holding the write lock across all of them is what makes the
    checks true when the act runs; per-step locks left gaps between steps where
    a peer could act on the same stale answer.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        # Probed before the schema creates anything: whether surfacing ever
        # wrote to this file decides what the rollup can claim was lost.
        # Lowercased, as SQLite resolves table names without regard to case.
        placeholders = ", ".join("?" for _ in _REQUIRED_TABLES)
        fresh_file = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                f"AND lower(name) IN ({placeholders})",
                _REQUIRED_TABLES,
            ).fetchone()
            is None
        )
        for statement in _schema_statements(_SCHEMA):
            db.execute(statement)
        _relax_surfacing_events_query_notnull(db)
        _add_missing_columns(db, "surfacing_faults", (("last_recovered_at", "REAL"),))
        # Must stay after the relax migration — see its docstring.
        _add_missing_columns(db, "surfacing_events", _EVENTS_ADDED_COLUMNS)
        _add_missing_columns(db, "surfacing_opportunities", _OPPORTUNITIES_ADDED_COLUMNS)
        # After the column migrations (the event trigger reads ``arm``) and in
        # the same transaction, before any purge can run (#1650).
        _install_surfacing_rollup(db, fresh_file=fresh_file)
        db.execute(
            "INSERT OR IGNORE INTO stm_meta (name, value) VALUES (?, ?)",
            (_HMAC_KEY_NAME, secrets.token_bytes(KEY_BYTES)),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _read_hmac_key(db: sqlite3.Connection) -> bytes:
    row = db.execute("SELECT value FROM stm_meta WHERE name = ?", (_HMAC_KEY_NAME,)).fetchone()
    if row is None or not isinstance(row[0], bytes) or len(row[0]) != KEY_BYTES:
        raise RuntimeError("surfacing feedback DB has no valid HMAC key in stm_meta")
    return row[0]


@dataclass(frozen=True)
class EventProvenance:
    """Collection-time facts about one delivered surfacing, stored on its event row.

    ``tool_use_id`` / ``host_session_id`` / ``host_agent_id`` are the host's own
    ids for the call, its session and (inside a subagent) its agent; together
    they name the transcript the call was written to. The host's ``cwd`` is
    deliberately not here: it is never stored.

    ``injected_chars``, ``id_advertised`` and ``header_digest`` describe the
    block as rendered when the row was queued. A later withdrawal of the
    advertised id (the write failed or outran its ceiling, and the block was
    re-rendered without it) is not reflected: a row that lands after that
    still carries the pre-withdrawal values.

    ``arm`` is ``shown`` or ``withheld`` when a holdout draw happened (else
    ``None``), and ``holdout_rate`` the rate that draw used. A ``withheld``
    row carries ``injected_chars = 0``; every other field matches what the
    same call would have written as ``shown``.
    """

    injected_chars: int | None = None
    tool_use_id: str | None = None
    host_session_id: str | None = None
    host_agent_id: str | None = None
    id_advertised: bool | None = None
    header_digest: str | None = None
    arm: str | None = None
    holdout_rate: float | None = None


@dataclass(frozen=True)
class MemoryPathInput:
    """One delivered memory as the engine saw it at render time.

    Carries the raw ``source_file`` and rendered ``preview`` to the store
    worker, which stores only their keyed hashes. ``eligible`` is decided by
    the caller from the path string alone (``grams.eligible_source``).
    """

    memory_id: str
    source_file: str | None
    preview: str
    eligible: bool


@dataclass(frozen=True)
class OpportunityRow:
    """One ``surfacing_opportunities`` row, assembled by the engine at the end
    of a call. Every field is already reduced to what may be stored — no
    argument value, path or query text reaches it."""

    id: str
    server: str
    tool: str
    arg_shape_json: str
    response_len: int
    gate_decision: str
    host_session_id: str | None = None
    query_digest: str | None = None
    surfacing_id: str | None = None
    score_scale: str | None = None
    arm: str | None = None
    holdout_rate: float | None = None


def _opt_text(value: str | None) -> str | None:
    return None if value is None else escape_lone_surrogates(value)


class FeedbackDbStatus(TypedDict):
    """Read-only schema snapshot returned by :func:`inspect_feedback_db`."""

    path: str
    exists: bool
    initialized: bool
    missing_tables: list[str]
    error: str | None


def _locate_db(db_path: Path) -> tuple[Path, bool]:
    """Resolve *db_path* and report whether it exists, for the read-only readers.

    Only a missing file or a non-directory parent means "does not exist". Any
    other lookup failure is raised, not folded into ``False``: ``stat()``
    raises ``PermissionError`` when a parent directory cannot be searched, and
    ``expanduser()`` raises ``RuntimeError`` when no home directory can be
    determined. ``Path.exists()`` cannot tell these apart — on Python 3.14 it
    returns ``False`` for the unreadable directory too. The readers report what
    is raised as their ``error`` field, like a DB that cannot be opened,
    rather than let it escape into a health report (#1092).
    """
    resolved = db_path.expanduser().resolve()
    try:
        resolved.stat()
    except (FileNotFoundError, NotADirectoryError):
        return resolved, False
    return resolved, True


def inspect_feedback_db(db_path: Path) -> FeedbackDbStatus:
    """Inspect surfacing feedback DB schema without creating or migrating it."""
    status: FeedbackDbStatus = {
        "path": str(db_path),
        "exists": False,
        "initialized": False,
        "missing_tables": list(_REQUIRED_TABLES),
        "error": None,
    }
    try:
        resolved, exists = _locate_db(db_path)
    except (OSError, RuntimeError) as exc:
        status["error"] = exception_summary(exc)
        return status
    status["path"] = str(resolved)
    status["exists"] = exists
    if not exists:
        return status

    try:
        db = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        status["error"] = exception_summary(exc)
        return status

    try:
        placeholders = ", ".join("?" for _ in _REQUIRED_TABLES)
        rows = db.execute(
            f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ({placeholders})",
            _REQUIRED_TABLES,
        ).fetchall()
    except sqlite3.Error as exc:
        status["error"] = exception_summary(exc)
        return status
    finally:
        db.close()

    present = {row[0] for row in rows}
    missing = [name for name in _REQUIRED_TABLES if name not in present]
    status["missing_tables"] = missing
    status["initialized"] = not missing
    return status


def load_hmac_key(db_path: Path) -> bytes:
    """Read the per-install HMAC key from an existing feedback DB, read-only.

    For offline readers that must hash exactly as collection does. The DB is
    opened ``mode=ro``, so a missing key is never minted here: it raises
    ``RuntimeError`` (as does a DB that cannot be opened), and only the store
    itself creates the key, on its first migration.
    """
    resolved = db_path.expanduser().resolve()
    if not resolved.exists():
        raise RuntimeError(f"surfacing feedback DB not found: {resolved}")
    try:
        db = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise RuntimeError(f"cannot open surfacing feedback DB: {exception_summary(exc)}") from exc
    try:
        return _read_hmac_key(db)
    except sqlite3.Error as exc:
        raise RuntimeError("surfacing feedback DB has no valid HMAC key in stm_meta") from exc
    finally:
        db.close()


def _grouped_counts(
    db: sqlite3.Connection, sql: str, params: Sequence[object]
) -> list[tuple[object, int]]:
    """``(value, count)`` rows, with TEXT that is not valid UTF-8 read as ``None``.

    ``text_factory`` applies to TEXT values only, so a BLOB still arrives as
    ``bytes``. Neither ``None`` nor ``bytes`` is in a vocabulary, so both fold
    to ``other`` instead of failing the fetch — the rollup keeps such a value
    for good once it is purged.
    """
    previous = db.text_factory
    db.text_factory = _decoded
    try:
        rows = db.execute(sql, params).fetchall()
    finally:
        db.text_factory = previous
    return [(value, int(count)) for value, count in rows]


def _read_surfacing_counts(
    db: sqlite3.Connection,
    summary: dict[str, object],
    tables: set[str],
    tool: str | None,
    *,
    all_time: bool,
) -> None:
    """Fill the event, opportunity and rating counts of *summary*.

    Retained rows always; with *all_time*, plus the rollup's buckets (#1650),
    which the caller has checked are whole. Buckets without a tool
    (``tool_known = 0``) count unfiltered only, as a NULL tool or a failed
    join does in the retained half.
    """
    params: list[object] = []
    where = ""
    if tool is not None:
        where = " WHERE tool = ?"
        params.append(tool)
    rolled_where = " AND tool_known = 1 AND tool = ?" if tool is not None else ""
    # Read-only opener, so a DB the running version has not migrated yet
    # may lack the ``arm`` column; without it no row was ever withheld.
    event_columns = {
        str(row[1]) for row in db.execute("PRAGMA table_info('surfacing_events')").fetchall()
    }
    shown_where = where
    withheld = 0
    if "arm" in event_columns:
        shown_where = f"{where} AND {_SHOWN_EVENT}" if where else f" WHERE {_SHOWN_EVENT}"
        withheld_where = f"{where} AND arm = 'withheld'" if where else " WHERE arm = 'withheld'"
        withheld = int(
            db.execute(f"SELECT COUNT(*) FROM surfacing_events{withheld_where}", params).fetchone()[
                0
            ]
        )
    shown = int(
        db.execute(f"SELECT COUNT(*) FROM surfacing_events{shown_where}", params).fetchone()[0]
    )
    if all_time:
        rolled_events = dict(
            _grouped_counts(
                db,
                f"SELECT value, TOTAL(count) FROM {_ROLLUP_TABLE} "
                f"WHERE kind = 'event'{rolled_where} GROUP BY value",
                params,
            )
        )
        shown += rolled_events.get("shown", 0)
        withheld += rolled_events.get("withheld", 0)
    summary["events_total"] = shown
    summary["withheld_total"] = withheld
    if all_time:
        # A tool counts once whether its shown events are retained, rolled up
        # or both; ``COUNT(DISTINCT)`` and ``UNION`` both leave NULL out.
        retained_tools = (
            f"{shown_where} AND tool IS NOT NULL" if shown_where else " WHERE tool IS NOT NULL"
        )
        summary["distinct_tools"] = db.execute(
            f"SELECT COUNT(*) FROM (SELECT tool FROM surfacing_events{retained_tools} "
            f"UNION SELECT tool FROM {_ROLLUP_TABLE} WHERE kind = 'event' "
            f"AND value = 'shown' AND count > 0{rolled_where} AND tool_known = 1)",
            [*params, *params],
        ).fetchone()[0]
    else:
        summary["distinct_tools"] = db.execute(
            f"SELECT COUNT(DISTINCT tool) FROM surfacing_events{shown_where}", params
        ).fetchone()[0]

    rolled_opportunities: list[tuple[object, int]] = []
    rolled_ratings: list[tuple[object, int]] = []
    if all_time:
        rolled_opportunities = _grouped_counts(
            db,
            f"SELECT value, TOTAL(count) FROM {_ROLLUP_TABLE} "
            f"WHERE kind = 'opportunity'{rolled_where} GROUP BY value",
            params,
        )
        rolled_ratings = _grouped_counts(
            db,
            f"SELECT value, TOTAL(count) FROM {_ROLLUP_TABLE} "
            f"WHERE kind = 'rating'{rolled_where} GROUP BY value",
            params,
        )

    if "surfacing_opportunities" in tables or rolled_opportunities:
        decision_rows: list[tuple[object, int]] = []
        if "surfacing_opportunities" in tables:
            decision_rows = _grouped_counts(
                db,
                f"SELECT gate_decision, COUNT(*) FROM surfacing_opportunities{where} "
                "GROUP BY gate_decision",
                params,
            )
        decisions = _fold_unrecognized(
            [*decision_rows, *rolled_opportunities], _known_gate_decision
        )
        summary["opportunity_decisions"] = decisions
        summary["opportunities_total"] = sum(decisions.values())

    if "surfacing_feedback" in tables or rolled_ratings:
        rating_rows: list[tuple[object, int]] = []
        if "surfacing_feedback" in tables:
            if tool is not None:
                rating_rows = _grouped_counts(
                    db,
                    "SELECT f.rating, COUNT(*) FROM surfacing_feedback f "
                    "JOIN surfacing_events e ON f.surfacing_id = e.id "
                    "WHERE e.tool = ? GROUP BY f.rating",
                    (tool,),
                )
            else:
                rating_rows = _grouped_counts(
                    db, "SELECT rating, COUNT(*) FROM surfacing_feedback GROUP BY rating", ()
                )
        distribution = _fold_unrecognized([*rating_rows, *rolled_ratings], _known_rating)
        summary["rating_distribution"] = distribution
        summary["total_feedback"] = sum(distribution.values())

    if all_time:
        earliest = db.execute(
            f"SELECT MIN(first_at) FROM (SELECT MIN({_finite_total_or_null('created_at')}) "
            f"AS first_at FROM surfacing_events{shown_where} "
            f"UNION ALL SELECT MIN(min_created_at) FROM {_ROLLUP_TABLE} "
            f"WHERE kind = 'event' AND value = 'shown'{rolled_where})",
            [*params, *params],
        ).fetchone()[0]
        rollup = summary.get("rollup")
        if isinstance(rollup, dict):
            rollup["earliest_created_at"] = float(earliest) if earliest is not None else None


def read_surfacing_summary(
    db_path: Path, tool: str | None = None, *, all_time: bool = False
) -> dict[str, object]:
    """Read surfacing event + feedback aggregates read-only from disk.

    Like :func:`inspect_feedback_db`, opens the DB read-only via ``?mode=ro``
    and never creates or migrates it. Deliberately excludes the ``recent``
    query previews that :meth:`FeedbackStore.get_stats` can surface — a stats
    summary must not leak (possibly unredacted) query text — so only counts
    and the rating distribution are returned.

    ``available`` is ``False`` when the file is missing or has no
    ``surfacing_events`` table. The optional ``tool`` filter matches the raw
    tool name.

    ``events_total`` counts surfacings, so a ``withheld`` holdout row is left
    out of it and counted in ``withheld_total``. A file written before the
    ``arm`` column existed is probed first and every row counts as shown.
    ``opportunities_total`` / ``opportunity_decisions`` read the opportunity
    log when the file has one. A gate decision or rating STM does not write is
    counted under ``other`` (``_fold_unrecognized``), and so is one that is
    not valid UTF-8.

    ``scope`` is ``"retained"``, or ``"all_time"`` when *all_time* is set: then
    the event, opportunity and rating counts are the retained rows plus
    ``surfacing_rollup`` (#1650), and a ``rollup`` key describes coverage:
    ``installed``, ``installed_at``, ``complete_from``, ``lost_before_install``
    (``None`` when unknown), ``earliest_created_at`` (the earliest counted
    shown event) and ``incomplete_before`` — set whenever the loss is not known
    to be zero, whatever the filter. While the rollup is not installed whole,
    those counts stay at zero (there is no fallback to the retained rows); the
    fault and diagnostic signals keep their 7-day window in both scopes.
    """
    summary: dict[str, object] = {
        "path": str(db_path),
        "available": False,
        "events_total": 0,
        "withheld_total": 0,
        "distinct_tools": 0,
        "opportunities_total": 0,
        "opportunity_decisions": {},
        "total_feedback": 0,
        "rating_distribution": {},
        "faults": {},
        "faults_last_at": None,
        "faults_window_days": _FAULT_SUMMARY_WINDOW_DAYS,
        "active_faults": {},
        "faults_recovery_supported": True,
        "diagnostics": {},
        "diagnostics_last_at": None,
        "active_diagnostics": {},
        "diagnostics_recovery_supported": True,
        "diagnostics_window_days": _FAULT_SUMMARY_WINDOW_DAYS,
        "error": None,
        "scope": "all_time" if all_time else "retained",
    }
    rollup: dict[str, object] = {
        "installed": False,
        "installed_at": None,
        "complete_from": None,
        "lost_before_install": None,
        "earliest_created_at": None,
        "incomplete_before": None,
    }
    if all_time:
        summary["rollup"] = rollup
    try:
        resolved, exists = _locate_db(db_path)
    except (OSError, RuntimeError) as exc:
        summary["error"] = exception_summary(exc)
        return summary
    summary["path"] = str(resolved)
    if not exists:
        return summary

    try:
        db = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        summary["error"] = exception_summary(exc)
        return summary

    try:
        if all_time:
            # One read transaction from the rollup check to the last count, so a
            # purge or an installation committed meanwhile is seen whole or not
            # at all.
            db.execute("BEGIN")
        tables = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "surfacing_events" not in tables:
            return summary

        # Schema-capability probe, hoisted above every empty-result early return:
        # the ``*_recovery_supported`` flags describe the FILE, not the filter,
        # so a refused filter must not report a pre-``last_recovered_at`` DB as
        # recovery-capable. Same placement rule as ``schema_outdated`` in
        # ``read_compression_summary``. Faults and diagnostics share the column
        # but get separate flags so a reader never gates fault rendering on a
        # diagnostics-named capability.
        fault_columns: set[str] = set()
        if "surfacing_faults" in tables:
            fault_columns = {
                str(row[1])
                for row in db.execute("PRAGMA table_info('surfacing_faults')").fetchall()
            }
            recovery_supported = "last_recovered_at" in fault_columns
            summary["diagnostics_recovery_supported"] = recovery_supported
            summary["faults_recovery_supported"] = recovery_supported

        rollup_whole = False
        if all_time:
            # The installer's own test, so a state it would repair never reads
            # as installed.
            objects, markers, _ = _surfacing_rollup_state(db)
            installed_at = _finite_float(markers.get(_ROLLUP_INSTALLED_KEY))
            complete_from = _finite_float(markers.get(_ROLLUP_COMPLETE_FROM_KEY))
            rollup_whole = (
                _surfacing_rollup_whole(objects, markers)
                and installed_at is not None
                and complete_from is not None
            )
            if rollup_whole:
                lost = _lost_count(markers.get(_ROLLUP_LOST_KEY))
                rollup.update(
                    {
                        "installed": True,
                        "installed_at": installed_at,
                        "complete_from": complete_from,
                        "lost_before_install": lost,
                        # The lost rows' tools and dates are unknown, so
                        # neither the filter nor the counted rows rule them out.
                        "incomplete_before": complete_from if lost != 0 else None,
                    }
                )

        if tool is not None and has_lone_surrogate(tool):
            # Cannot be bound as a SQLite parameter and can never match a stored
            # row, so report empty-but-available rather than raising.
            summary["available"] = True
            return summary

        # Without a whole rollup an all-time count would silently be a
        # retained one, so none is reported; the 7-day signals below still are.
        if not all_time or rollup_whole:
            _read_surfacing_counts(db, summary, tables, tool, all_time=all_time)

        # Fault counters (durable degraded-dependency signal). Guarded on
        # table presence like ``surfacing_feedback`` above: a DB last written
        # by a pre-faults version simply reports empty counters rather than
        # erroring the whole summary.
        if "surfacing_faults" in tables:
            # Filter on the ``day`` column (calendar-day granularity matching
            # the row aggregation), not a sub-day ``last_at`` cutoff that would
            # over-count a boundary day's whole bucket. Lower bound is inclusive
            # of today plus the prior WINDOW-1 days.
            cutoff_day = time.strftime(
                "%Y-%m-%d",
                time.gmtime(time.time() - (_FAULT_SUMMARY_WINDOW_DAYS - 1) * 86400.0),
            )
            fault_where = " WHERE day >= ?"
            fault_params: list[object] = [cutoff_day]
            if tool is not None:
                fault_where += " AND tool = ?"
                fault_params.append(tool)
            signal_rows = db.execute(
                "SELECT kind, SUM(count), MAX(last_at) FROM surfacing_faults"
                f"{fault_where} GROUP BY kind",
                fault_params,
            ).fetchall()
            fault_rows = [row for row in signal_rows if row[0] in FAULT_KINDS]
            diagnostic_rows = [row for row in signal_rows if row[0] in DIAGNOSTIC_KINDS]
            summary["faults"] = {row[0]: row[1] for row in fault_rows}
            summary["faults_last_at"] = max((row[2] for row in fault_rows), default=None)
            summary["faults_window_days"] = _FAULT_SUMMARY_WINDOW_DAYS
            summary["diagnostics"] = {row[0]: row[1] for row in diagnostic_rows}
            summary["diagnostics_last_at"] = max((row[2] for row in diagnostic_rows), default=None)
            summary["diagnostics_window_days"] = _FAULT_SUMMARY_WINDOW_DAYS
            if "last_recovered_at" in fault_columns:
                # One episode-aware pass over both partitions: a kind is still
                # "active" when its newest occurrence postdates its newest
                # recovery. Partitioned in Python like ``signal_rows`` above so
                # faults and diagnostics stay separable for readers that must
                # never describe a miscalibrated-but-healthy search as a fault.
                #
                # Episodes are per ``(server, tool, kind)``, so the HAVING must
                # run in an inner query grouped that way and only THEN roll up
                # by kind. Comparing the maxima of an already-kind-wide group
                # lets one key's newer recovery cancel out another key's older
                # but still-open fault — a false all-clear whenever two servers
                # or tools share a kind.
                active_rows = db.execute(
                    "SELECT kind, SUM(events) FROM ("
                    "SELECT server, tool, kind, SUM(count) AS events "
                    "FROM surfacing_faults"
                    f"{fault_where} GROUP BY server, tool, kind "
                    "HAVING MAX(last_at) > COALESCE(MAX(last_recovered_at), 0)"
                    ") GROUP BY kind",
                    fault_params,
                ).fetchall()
                summary["active_diagnostics"] = {
                    row[0]: row[1] for row in active_rows if row[0] in DIAGNOSTIC_KINDS
                }
                summary["active_faults"] = {
                    row[0]: row[1] for row in active_rows if row[0] in FAULT_KINDS
                }
            # No ``else``: the ``*_recovery_supported`` flags were already set
            # from ``fault_columns`` above, before any early return could skip
            # them.

        summary["available"] = True
    except sqlite3.Error as exc:
        summary["error"] = exception_summary(exc)
        return summary
    finally:
        db.close()

    return summary


class FeedbackRejection(StrEnum):
    """Why a feedback write did not land.

    ``record_feedback`` returns ``None`` on success and one of these
    otherwise. It exists because the two most common rejections are not the
    same news to the caller: an absent event means the handle is dead, while
    a memory that is not part of the event means the handle is fine and one
    argument was wrong. Folding both into ``False`` made the renderer report
    the first for both, so an agent that mis-typed a ``memory_id`` was told
    its surfacing handle no longer existed and stopped rating (#1023).
    """

    #: The store is closed; nothing can be written now.
    STORE_CLOSED = "store_closed"
    #: An identifier could not be encoded, so it can address nothing.
    UNUSABLE_IDENTIFIER = "unusable_identifier"
    #: No ``surfacing_events`` row carries this id.
    EVENT_NOT_FOUND = "event_not_found"
    #: The event exists, but its stored ``memory_ids`` will not parse.
    EVENT_MEMORY_IDS_UNREADABLE = "event_memory_ids_unreadable"
    #: The event exists and this memory is simply not one it surfaced.
    MEMORY_NOT_IN_EVENT = "memory_not_in_event"


class FeedbackStore:
    """SQLite store for surfacing events and feedback ratings.

    **Thread-safe, and the writes are meant to run off the event loop.**
    Every method is synchronous, but a caller living on an asyncio loop must
    hand the write paths (``record_surfacing`` / ``record_feedback`` /
    ``mark_surfaced`` / ``save_adjustment`` / the fault counters / the
    ``cleanup_*`` sweeps) to the shared worker in
    ``memtomem_stm.surfacing.store_io``. They used to run inline, which was
    accepted while one MCP client served one call at a time; #874 made the
    daemon run several surfacing calls at once, and the write lock here is
    file-wide across every process pointing at this DB (the proxy's own store,
    ``mms tune``'s retention purge). A write that waits out a peer inside
    ``busy_timeout`` froze the whole loop — including the ``asyncio.timeout_at``
    timers meant to shed the requests that were piling up behind it (#996).

    Two connections make that split safe:

    - ``_db`` is the writer, serialized by ``_lock``. Schema and migrations run
      on it during :meth:`initialize`, before anything else can reach it.
    - ``_read_db`` is a second connection for the read/stat methods, serialized
      by ``_read_lock``. Under WAL a reader never waits on a writer, so a read
      left on the loop cannot block behind a worker write that is waiting out a
      peer. It opens with a deliberately short lock budget: the only thing it
      can still wait for is WAL recovery, and a loop-side read must not spend
      the writer's multi-second budget on that. Two readers do still exclude
      each other — the loop's demotion lookup can wait for the tuner's counts
      on the worker — but the lock is taken per method, and the methods that
      run there are indexed aggregates over a retention-bounded table, so the
      wait is one query rather than a lock budget. Methods issuing several
      queries take :meth:`_reading` instead, which pins one snapshot for the
      answer.

    Both connections are ``check_same_thread=False`` and are re-read *inside*
    the lock by every method, so a :meth:`close` racing an in-flight write on
    the worker degrades to this class's documented no-op instead of raising
    from a half-closed connection.

    Four writes still run on the caller's thread, all of them outside request
    service and named here so the exception list stays honest:
    :meth:`initialize` (schema and migrations), the engine constructor's
    startup retention sweep, and ``AutoTuner``'s re-clamp of persisted
    adjustments — those three run while the server is being built, before it
    can accept a call — plus :meth:`close` at teardown.
    """

    _READ_BUSY_TIMEOUT_MS = 250

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db: sqlite3.Connection | None = None
        self._read_db: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._read_lock = threading.Lock()
        # Committed by ``initialize`` before the first event can be written, so
        # a reader that pins its fingerprint never sees the key change.
        self._hmac_key: bytes | None = None

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def hmac_key(self) -> bytes | None:
        """The per-install HMAC key, or ``None`` until ``initialize`` commits it.

        For in-process writers that must hash under the same key as this store
        (the surfacing engine's query digest); offline readers use
        :func:`load_hmac_key`.
        """
        return self._hmac_key

    def initialize(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = sqlite3.connect(str(self._db_path), check_same_thread=False)
        read_db: sqlite3.Connection | None = None
        try:
            ensure_private_db_files(self._db_path)
            tune_connection(db)
            _migrate(db)
            hmac_key = _read_hmac_key(db)
            # Opened only once the schema is final: the reader runs no DDL of
            # its own, so it must never observe a half-migrated table.
            read_db = sqlite3.connect(str(self._db_path), check_same_thread=False)
            tune_connection(read_db, busy_timeout_ms=self._READ_BUSY_TIMEOUT_MS)
        except Exception:
            if read_db is not None:
                read_db.close()
            db.close()
            raise
        self._db = db
        self._read_db = read_db
        self._hmac_key = hmac_key

    @contextlib.contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection | None]:
        """Read under one snapshot, for the methods that issue several queries.

        Writes now land on a worker thread, so a peer statement can commit
        between two of a reader's queries and hand back an answer that
        contradicts itself — an event total that predates the per-tool
        breakdown counted beside it. An explicit read transaction pins one
        version of the database for the whole method; under WAL it blocks no
        writer, it only stops this reader from seeing that writer land
        mid-answer. Yields ``None`` when the store is closed, which is every
        caller's existing empty-result path.
        """
        with self._read_lock:
            db = self._read_db
            if db is None:
                yield None
                return
            db.execute("BEGIN")
            try:
                yield db
            finally:
                # Read-only: rollback is how the snapshot is released.
                db.rollback()

    def close(self) -> None:
        """Close both connections, waiting out an in-flight write.

        Taking ``_lock`` is what makes the wait: a write already running on the
        worker finishes and commits rather than having the connection closed
        from under it. How long that takes is the statement's own business —
        ``busy_timeout`` caps waiting for the file's lock, not the runtime of a
        wide ``DELETE`` that already holds it — so a caller on the event loop
        must not call this directly. ``store_io.close_store_on_worker`` is how
        both teardown paths reach it: once its slot on the same FIFO worker
        is reached, the close runs *after* that worker's writes rather than
        competing with them, so it does not land between the two statements
        of a delivery write there. If the teardown gives up first and the
        slot is dropped, or a write is still running on a worker another
        teardown retired, the close waits here — the case this lock exists
        for.

        A write queued behind the close's slot on the same worker either is
        dropped with the queue or runs after a successful close, finds a
        closed store, and takes the no-op path every method documents. A
        write that goes to a replacement worker after a retirement is not
        ordered against a close still waiting here.
        """
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
        with self._read_lock:
            if self._read_db is not None:
                self._read_db.close()
                self._read_db = None

    def record_surfacing(
        self,
        surfacing_id: str,
        server: str,
        tool: str,
        query: str,
        memory_ids: list[str],
        scores: list[float],
        score_scale: str | None = None,
        provenance: EventProvenance | None = None,
        memory_paths: Sequence[MemoryPathInput] = (),
    ) -> bool:
        """Write one surfacing event row. ``False`` when the store is closed.

        The caller advertises this row's ID to the agent, so "closed" cannot
        be a silent success: a teardown that closes the store while a call is
        still in flight would otherwise leave the agent holding a feedback
        handle that resolves to nothing.

        *memory_paths* rows land in the same transaction as the event, and only
        when the event row was actually inserted (a replayed ID adds nothing).
        Their hashes are computed before the lock is taken, so a failure there
        writes nothing; a failure after
        the INSERT rolls the event back with its paths. Either way no event can
        exist without the path rows a later reader needs to interpret it.
        """
        if self._db is None:
            return False
        require_utf8_identifier(surfacing_id, "surfacing_id")
        require_utf8_identifier(server, "server")
        require_utf8_identifier(tool, "tool")
        for index, memory_id in enumerate(memory_ids):
            require_utf8_identifier(memory_id, f"memory_ids[{index}]")
        safe_query = escape_lone_surrogates(query)
        safe_score_scale = escape_lone_surrogates(score_scale) if score_scale is not None else None
        prov = provenance or EventProvenance()
        path_rows = self._memory_path_rows(surfacing_id, memory_ids, memory_paths)
        with self._lock:
            db = self._db
            if db is None:
                return False
            try:
                cursor = db.execute(
                    "INSERT OR IGNORE INTO surfacing_events "
                    "(id, server, tool, query, memory_ids, scores, created_at, score_scale, "
                    "injected_chars, tool_use_id, host_session_id, host_agent_id, "
                    "id_advertised, header_digest, arm, holdout_rate) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        surfacing_id,
                        server,
                        tool,
                        safe_query,
                        json.dumps(memory_ids),
                        json.dumps(scores),
                        time.time(),
                        safe_score_scale,
                        prov.injected_chars,
                        _opt_text(prov.tool_use_id),
                        _opt_text(prov.host_session_id),
                        _opt_text(prov.host_agent_id),
                        None if prov.id_advertised is None else int(prov.id_advertised),
                        prov.header_digest,
                        prov.arm,
                        prov.holdout_rate,
                    ),
                )
                if cursor.rowcount == 1 and path_rows:
                    db.executemany(
                        "INSERT OR IGNORE INTO surfacing_memory_paths "
                        "(surfacing_id, memory_id, eligible, path_hash_lexical, "
                        "dir_hashes, basename_hash, snippet_grams) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        path_rows,
                    )
                db.commit()
            except Exception:
                self._abandon_transaction(db, "surfacing event")
                raise
        return True

    def record_opportunity(self, row: OpportunityRow) -> bool:
        """Write one opportunity row. ``False`` when the store is closed.

        Queued fire-and-forget by the engine; nothing reads the result back,
        so a closed store is just a lost row.
        """
        if self._db is None:
            return False
        require_utf8_identifier(row.id, "id")
        require_utf8_identifier(row.server, "server")
        require_utf8_identifier(row.tool, "tool")
        with self._lock:
            db = self._db
            if db is None:
                return False
            try:
                db.execute(
                    "INSERT OR IGNORE INTO surfacing_opportunities "
                    "(id, host_session_id, server, tool, arg_shape_json, response_len, "
                    "query_digest, gate_decision, surfacing_id, score_scale, created_at, "
                    "arm, holdout_rate) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row.id,
                        _opt_text(row.host_session_id),
                        row.server,
                        row.tool,
                        row.arg_shape_json,
                        row.response_len,
                        row.query_digest,
                        escape_lone_surrogates(row.gate_decision),
                        _opt_text(row.surfacing_id),
                        _opt_text(row.score_scale),
                        time.time(),
                        row.arm,
                        row.holdout_rate,
                    ),
                )
                db.commit()
            except Exception:
                self._abandon_transaction(db, "surfacing opportunity")
                raise
        return True

    def _memory_path_rows(
        self,
        surfacing_id: str,
        memory_ids: list[str],
        memory_paths: Sequence[MemoryPathInput],
    ) -> list[tuple[object, ...]]:
        """Hash each delivered memory's path and preview into a storable row.

        Pure string work on the store worker: nothing here touches the
        filesystem, so no path on a stalled mount can hold the worker. Raw
        paths and preview text stop here; only keyed hashes are returned.
        """
        if not memory_paths:
            return []
        key = self._hmac_key
        if key is None:
            raise RuntimeError("surfacing feedback store has no HMAC key; initialize() first")
        delivered = set(memory_ids)
        rows: list[tuple[object, ...]] = []
        for item in memory_paths:
            if item.memory_id not in delivered:
                raise ValueError(f"memory path row for undelivered memory {item.memory_id!r}")
            lexical: str | None = None
            dirs: str | None = None
            basename: str | None = None
            if item.eligible and item.source_file is not None:
                lexical_key = path_key(item.source_file)
                lexical = keyed_hash(lexical_key, key)
                dirs = json.dumps([keyed_hash(a, key) for a in ancestor_keys(lexical_key)])
                basename = keyed_hash(basename_key(lexical_key), key)
            rows.append(
                (
                    surfacing_id,
                    item.memory_id,
                    int(item.eligible),
                    lexical,
                    dirs,
                    basename,
                    json.dumps(snippet_grams(item.preview, key)),
                )
            )
        return rows

    def record_fault(self, server: str, tool: str, kind: str, *, at: float | None = None) -> None:
        """Increment the durable per-day fault counter for (server, tool, kind).

        Unknown *kind* values are dropped (defensively, not raised): the
        caller sits on the surfacing hot path's failure branches, where a
        taxonomy drift must degrade to a missing counter, never to a new
        exception. Day buckets are UTC so counters aggregate stably across
        processes regardless of host timezone.

        A new fault reopens the episode by clearing the row's recovery stamp
        (``reset_recovery``), mirroring :meth:`record_diagnostic`: readers
        treat a kind as active while its newest occurrence postdates its
        newest recovery, so a re-break must not read as still-recovered.

        *at* is when the fault was observed, defaulting to now. A caller that
        queues this write on a worker must pass the observation time: the
        recovery guard compares ``last_at <= recovered_at``, so a fault that
        executes late — after the caller took the timestamp for a later
        recovery — would otherwise stamp a row the recovery can no longer
        close, and the episode would read active on evidence that disproved it.

        This orders a queue against itself, not against a peer process. A
        recovery a PEER wrote while this fault sat in the queue updates rows
        that exist at that moment, so it cannot match a row this write has yet
        to insert, and the insert then opens an episode the peer's success had
        already answered. Nothing in a shared day-aggregated row can close that
        window — the peer would have to leave a recovery watermark for a key
        with no row yet. It stays open only until the next healthy round trip
        on that key, in either process, because the recovery write is
        deliberately unlatched and re-runs on every success.
        """
        self._record_signal(server, tool, kind, FAULT_KINDS, reset_recovery=True, at=at)

    def record_diagnostic(
        self, server: str, tool: str, kind: str, *, at: float | None = None
    ) -> None:
        """Increment a durable advisory diagnostic counter.

        Diagnostics share the day-aggregated fault table for bounded storage,
        but readers partition them so operator guidance remains accurate.
        *at* carries the observation time for a queued write, exactly as in
        :meth:`record_fault`.
        """
        self._record_signal(
            server,
            tool,
            kind,
            DIAGNOSTIC_KINDS,
            reset_recovery=True,
            at=at,
        )

    def record_diagnostic_recovery(self, server: str, tool: str, kind: str) -> None:
        """Mark all existing rows for one diagnostic episode as recovered.

        Thin wrapper over :meth:`record_diagnostic_recoveries` so the
        already-closed guard and the kind filter live in one place.
        """
        self.record_diagnostic_recoveries(server, tool, frozenset({kind}), recovered_at=time.time())

    def record_diagnostic_recoveries(
        self,
        server: str,
        tool: str,
        kinds: frozenset[str] = DIAGNOSTIC_KINDS,
        *,
        recovered_at: float,
    ) -> None:
        """Close one key's diagnostic episodes in ONE statement.

        The engine writes this on every healthy or scale-suspended batch
        rather than latching "already recovered" per process, mirroring
        :meth:`record_fault_recovery`: the rows are shared by every process
        pointing at this DB, so a per-process latch goes stale the moment a
        peer reopens the episode. Already-closed rows are left alone, so the
        repeat writes that rule implies cost one statement matching no row.
        """
        self._close_episodes(
            ((server, tool, kinds),),
            DIAGNOSTIC_KINDS,
            recovered_at=recovered_at,
            what="diagnostic recovery",
        )

    def record_fault_recovery(
        self,
        server: str,
        tool: str,
        *,
        recovered_at: float,
        kinds: frozenset[str] = FAULT_KINDS,
    ) -> None:
        """Mark the fault episodes disproved by a successful surfacing closed.

        By default closes *every* :data:`FAULT_KINDS` episode for
        ``(server, tool)`` in one statement: the caller has proved a full LTM
        round trip succeeded, which disproves each degraded-dependency kind at
        once, and they are not independently observable from the success side.
        The engine narrows *kinds* to ``circuit_open`` for the keys its breaker
        blocked, which the success proves nothing else about.

        Always keyed — an un-keyed sweep would let one process's healthy round
        trip stamp a peer's still-open episode, and the rows are shared by
        everything pointing at this DB.

        *recovered_at* is the moment the round trip succeeded, not the moment
        of this write, and rows are matched with ``last_at <= recovered_at``:
        a fault recorded after that instant — by this process or a peer, whose
        writes this store's lock does not order — stays active, because the
        success is no evidence about it. A fault sharing the timestamp exactly,
        which a coarse clock makes possible, is stamped recovered; these
        counters are advisory and the next fault reopens the episode.

        Already-closed rows are left alone (``last_recovered_at`` is only
        advanced while the episode is open), so re-running this on an
        unchanged key writes nothing.

        A row is a day-aggregate shared by every process writing this DB, so
        closing it closes what a peer recorded for the same key too. That is
        the granularity the table has; the peer's next fault on that key
        reopens the episode through :meth:`record_fault`'s reset.
        """
        self.record_fault_recoveries(((server, tool, kinds),), recovered_at=recovered_at)

    def record_fault_recoveries(
        self,
        entries: Iterable[tuple[str, str, frozenset[str]]],
        *,
        recovered_at: float,
    ) -> None:
        """Close several keys' episodes in ONE transaction.

        The engine closes the successful key and the keys its breaker turned
        away together. Committing them separately would let a mid-batch
        failure leave the DB half-recovered, and a restart before the retry
        would show the survivors as broken with the breaker long closed.
        Per-key semantics are :meth:`record_fault_recovery`'s.
        """
        self._close_episodes(entries, FAULT_KINDS, recovered_at=recovered_at, what="fault recovery")

    def _close_episodes(
        self,
        entries: Iterable[tuple[str, str, frozenset[str]]],
        allowed_kinds: frozenset[str],
        *,
        recovered_at: float,
        what: str,
    ) -> None:
        """Close every entry's still-open episodes in one transaction.

        Shared by the fault and diagnostic recovery paths so the WHERE guard
        — including ``last_recovered_at IS NULL OR last_recovered_at <
        last_at``, which makes a repeat write match nothing — cannot drift
        between them. *allowed_kinds* keeps each caller inside its own
        taxonomy: a fault recovery must never stamp a diagnostic row.
        """
        if self._db is None:
            return
        statements: list[tuple[str, tuple[object, ...]]] = []
        for server, tool, kinds in entries:
            if has_lone_surrogate(server) or has_lone_surrogate(tool):
                continue
            selected = sorted(kinds & allowed_kinds)
            if not selected:
                continue
            kind_placeholders = ", ".join("?" for _ in selected)
            statements.append(
                (
                    "UPDATE surfacing_faults SET last_recovered_at = ? "
                    f"WHERE server = ? AND tool = ? AND kind IN ({kind_placeholders}) "
                    "AND last_at <= ? "
                    "AND (last_recovered_at IS NULL OR last_recovered_at < last_at)",
                    (recovered_at, server, tool, *selected, recovered_at),
                )
            )
        if not statements:
            return
        with self._lock:
            db = self._db
            if db is None:
                return
            try:
                for sql, params in statements:
                    db.execute(sql, params)
                db.commit()
            except Exception:
                self._abandon_transaction(db, what)
                raise

    def _abandon_transaction(self, db: sqlite3.Connection, what: str) -> None:
        """Leave no pending transaction behind after a failed write.

        A failing ``execute`` or ``commit`` leaves the transaction OPEN, and
        the next unrelated write on this connection commits those rows as a
        side effect of its own work — a fault counter silently publishing a
        half-applied recovery, say. Rolling back is what prevents that.

        A rollback that ITSELF fails is only logged. Dropping the connection
        looks safer but is not: a ``None`` connection makes every write a SILENT
        no-op, and ``record_surfacing`` returning without writing leaves the
        agent holding an advertised feedback ID that resolves to nothing —
        whereas a raising write makes the engine re-render without the dead
        handle. A connection whose rollback fails is broken anyway, so its next
        write raises and degrades through the paths that already exist.

        Called from inside ``self._lock`` with the connection the failed write
        used, so a concurrent :meth:`close` cannot swap it for ``None`` between
        the failure and the rollback; never raises, so the caller's original
        exception is what propagates.
        """
        try:
            db.rollback()
        except Exception:
            logger.warning(
                "Rollback after a failed %s write failed; the surfacing feedback "
                "connection may hold an uncommitted transaction",
                what,
                exc_info=True,
            )

    def _record_signal(
        self,
        server: str,
        tool: str,
        kind: str,
        allowed_kinds: frozenset[str],
        *,
        reset_recovery: bool = False,
        at: float | None = None,
    ) -> None:
        if self._db is None or kind not in allowed_kinds:
            return
        if has_lone_surrogate(server) or has_lone_surrogate(tool):
            return
        now = time.time() if at is None else at
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        # A queued write can execute after a peer already recorded a NEWER
        # observation for the same row, so neither field may be assigned
        # unconditionally. ``last_at`` keeps the newest of the two — moving it
        # backward would let a recovery taken between them satisfy
        # ``last_at <= recovered_at`` and close an episode the peer's fault
        # should hold open. The recovery stamp clears only for a fault that is
        # not OLDER than it: ties still reopen, which is the documented rule on
        # a clock too coarse to separate two adjacent writes (see
        # ``record_fault_recovery``), while a fault that recovery already
        # answered no longer reopens the episode after the fact.
        recovery_update = (
            ", last_recovered_at = CASE"
            " WHEN excluded.last_at >= COALESCE(surfacing_faults.last_recovered_at, 0)"
            " THEN NULL ELSE surfacing_faults.last_recovered_at END"
            if reset_recovery
            else ""
        )
        with self._lock:
            db = self._db
            if db is None:
                return
            try:
                db.execute(
                    "INSERT INTO surfacing_faults (day, server, tool, kind, count, last_at) "
                    "VALUES (?, ?, ?, ?, 1, ?) "
                    "ON CONFLICT(day, server, tool, kind) "
                    "DO UPDATE SET count = count + 1, "
                    "last_at = MAX(surfacing_faults.last_at, excluded.last_at)" + recovery_update,
                    (day, server, tool, kind, now),
                )
                db.commit()
            except Exception:
                # Same guarantee the recovery batch gets: a failed counter
                # write must not leave a row pending for someone else's commit
                # to publish. The engine's breaker bookkeeping reads a raised
                # exception as "nothing landed", so that has to be true.
                self._abandon_transaction(db, "fault counter")
                raise

    def delete_faults_older_than(self, retention_seconds: float) -> int:
        """Delete day-aggregated fault rows whose ``last_at`` is past the
        retention window. Returns the number of rows deleted. Rows are one
        per (day, server, tool, kind), so the table stays tiny even before
        cleanup — this bound exists for symmetry with the #584 event-row
        retention, not because the scan cost is material.
        """
        if self._db is None or retention_seconds <= 0:
            return 0
        cutoff = time.time() - retention_seconds
        with self._lock:
            db = self._db
            if db is None:
                return 0
            cur = db.execute("DELETE FROM surfacing_faults WHERE last_at < ?", (cutoff,))
            db.commit()
        return cur.rowcount if cur.rowcount is not None and cur.rowcount > 0 else 0

    def record_feedback(
        self,
        surfacing_id: str,
        rating: str,
        memory_id: str | None = None,
    ) -> FeedbackRejection | None:
        """Write one rating. ``None`` on success, else why it was refused.

        The reason is returned rather than rendered here: the wording belongs
        to the caller that faces the agent, but the *distinction* is only
        knowable at this layer, which is why the two cannot be rejoined into
        a bool (#1023).
        """
        if self._db is None:
            return FeedbackRejection.STORE_CLOSED
        if has_lone_surrogate(surfacing_id):
            return FeedbackRejection.UNUSABLE_IDENTIFIER
        if memory_id is not None and has_lone_surrogate(memory_id):
            return FeedbackRejection.UNUSABLE_IDENTIFIER
        with self._lock:
            db = self._db
            if db is None:
                return FeedbackRejection.STORE_CLOSED
            # Verify surfacing event exists
            event = db.execute(
                "SELECT memory_ids FROM surfacing_events WHERE id = ?", (surfacing_id,)
            ).fetchone()
            if not event:
                return FeedbackRejection.EVENT_NOT_FOUND
            if memory_id is not None:
                try:
                    event_memory_ids = json.loads(event[0])
                except (json.JSONDecodeError, TypeError):
                    return FeedbackRejection.EVENT_MEMORY_IDS_UNREADABLE
                if memory_id not in event_memory_ids:
                    return FeedbackRejection.MEMORY_NOT_IN_EVENT
            db.execute(
                "INSERT INTO surfacing_feedback (surfacing_id, memory_id, rating, created_at) "
                "VALUES (?, ?, ?, ?)",
                (surfacing_id, memory_id, rating, time.time()),
            )
            db.commit()
        return None

    def get_memory_ids_for_surfacing(self, surfacing_id: str) -> list[str]:
        """Return memory_ids from a surfacing event."""
        with self._read_lock:
            db = self._read_db
            if db is None or has_lone_surrogate(surfacing_id):
                return []
            row = db.execute(
                "SELECT memory_ids FROM surfacing_events WHERE id = ?", (surfacing_id,)
            ).fetchone()
            if not row:
                return []
            return _load_safe_memory_ids(row[0])

    def get_feedback_count(self, tool: str | None = None) -> int:
        """Return the durable feedback watermark for auto-tuning."""
        with self._read_lock:
            db = self._read_db
            if db is None:
                return 0
            if tool is None:
                row = db.execute("SELECT COUNT(*) FROM surfacing_feedback").fetchone()
            else:
                if has_lone_surrogate(tool):
                    return 0
                row = db.execute(
                    "SELECT COUNT(*) FROM surfacing_feedback f "
                    "JOIN surfacing_events e ON e.id = f.surfacing_id WHERE e.tool = ?",
                    (tool,),
                ).fetchone()
            return int(row[0]) if row else 0

    def get_negative_feedback_counts(self, memory_ids: list[str]) -> dict[str, int]:
        """Return durable negative-feedback event counts for memory IDs.

        Counts distinct ``surfacing_id`` values, not raw feedback rows, so
        repeated submissions for the same surfacing event cannot trigger
        demotion by themselves. Explicit per-memory feedback is counted
        directly from ``surfacing_feedback.memory_id``. Legacy blanket
        negatives (``memory_id IS NULL``) are expanded from the parent
        event's ``memory_ids`` JSON without relying on SQLite JSON1.
        """
        with self._reading() as db:
            if db is None or not memory_ids:
                return {}

            # Drop the unencodable ids, not the batch. They cannot be bound as
            # SQLite parameters, but they also cannot match a stored row — the
            # write paths refuse them — so their count is known to be 0 without
            # asking. Failing the whole call instead would answer 0 for every
            # *valid* id too, and the caller reads that as "nothing has enough
            # negatives": a memory the agent rated ``not_relevant`` past the
            # threshold would resurface for as long as one bad id rode along in
            # the same candidate set. Same leaf-filtering shape as
            # ``_load_safe_memory_ids``.
            target_ids = [
                mid
                for mid in dict.fromkeys(str(mid) for mid in memory_ids)
                if not has_lone_surrogate(mid)
            ]
            if not target_ids:
                return {}
            event_ids_by_memory: dict[str, set[str]] = {mid: set() for mid in target_ids}
            target_set = set(target_ids)

            placeholders = ", ".join("?" for _ in target_ids)
            rating_placeholders = ", ".join("?" for _ in _NEGATIVE_FEEDBACK_RATINGS)
            explicit_rows = db.execute(
                "SELECT DISTINCT memory_id, surfacing_id FROM surfacing_feedback "
                f"WHERE memory_id IN ({placeholders}) "
                f"AND rating IN ({rating_placeholders})",
                (*target_ids, *_NEGATIVE_FEEDBACK_RATINGS),
            ).fetchall()
            for memory_id, surfacing_id in explicit_rows:
                event_ids_by_memory[str(memory_id)].add(str(surfacing_id))

            blanket_rows = db.execute(
                "SELECT DISTINCT f.surfacing_id, e.memory_ids FROM surfacing_feedback f "
                "JOIN surfacing_events e ON f.surfacing_id = e.id "
                "WHERE f.memory_id IS NULL "
                f"AND f.rating IN ({rating_placeholders})",
                _NEGATIVE_FEEDBACK_RATINGS,
            ).fetchall()
            for surfacing_id, event_memory_ids_json in blanket_rows:
                try:
                    event_memory_ids = json.loads(event_memory_ids_json)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(event_memory_ids, list):
                    continue
                for memory_id in event_memory_ids:
                    mid = str(memory_id)
                    if mid in target_set:
                        event_ids_by_memory[mid].add(str(surfacing_id))

            return {mid: len(event_ids) for mid, event_ids in event_ids_by_memory.items()}

    def get_surfacing_event(self, surfacing_id: str) -> dict | None:
        """Return ``{server, tool, memory_ids}`` for a surfacing event.

        Used by cache-invalidation on negative feedback — the feedback
        handler needs (server, tool) along with memory_ids to key the
        in-memory invalidation set against ``SurfacingCache`` entries.
        Returns ``None`` if the event does not exist.
        """
        with self._read_lock:
            db = self._read_db
            if db is None or has_lone_surrogate(surfacing_id):
                return None
            row = db.execute(
                "SELECT server, tool, memory_ids FROM surfacing_events WHERE id = ?",
                (surfacing_id,),
            ).fetchone()
            if not row:
                return None
            try:
                memory_ids = json.loads(row[2])
            except (json.JSONDecodeError, TypeError):
                memory_ids = []
            return {"server": row[0], "tool": row[1], "memory_ids": memory_ids}

    def get_tool_feedback_summary(self, tool: str | None = None) -> dict:
        """Get feedback summary, optionally filtered by tool."""
        with self._reading() as db:
            if db is None:
                return {"total_surfacings": 0, "total_feedback": 0, "by_rating": {}}
            if tool is not None and has_lone_surrogate(tool):
                return {"total_surfacings": 0, "total_feedback": 0, "by_rating": {}}

            if tool:
                total_surfacings = db.execute(
                    f"SELECT COUNT(*) FROM surfacing_events WHERE tool = ? AND {_SHOWN_EVENT}",
                    (tool,),
                ).fetchone()[0]
                rows = db.execute(
                    "SELECT f.rating, COUNT(*) FROM surfacing_feedback f "
                    "JOIN surfacing_events e ON f.surfacing_id = e.id "
                    "WHERE e.tool = ? GROUP BY f.rating",
                    (tool,),
                ).fetchall()
            else:
                total_surfacings = db.execute(
                    f"SELECT COUNT(*) FROM surfacing_events WHERE {_SHOWN_EVENT}"
                ).fetchone()[0]
                rows = db.execute(
                    "SELECT rating, COUNT(*) FROM surfacing_feedback GROUP BY rating"
                ).fetchall()

            by_rating = {r[0]: r[1] for r in rows}
            total_feedback = sum(by_rating.values())

            return {
                "total_surfacings": total_surfacings,
                "total_feedback": total_feedback,
                "by_rating": by_rating,
            }

    def get_stats(
        self,
        tool: str | None = None,
        since: float | None = None,
        limit: int = 10,
    ) -> dict:
        """Aggregate surfacing_events + surfacing_feedback for observability.

        Shape mirrors ``CompressionFeedbackStore.get_stats`` in spirit but
        is wider because surfacing has a richer event record (query,
        memory_ids, scores). Empty DB / empty filter range returns zeros
        with all collections empty — callers can rely on keys always
        being present.

        Args:
            tool: If set, restrict to one upstream tool.
            since: Unix timestamp lower bound for ``created_at``.
            limit: Max rows in the ``recent`` tail (``<=0`` disables).

        Every event aggregate counts surfacings only: a holdout ``withheld``
        row reached no one, so it is left out and counted in
        ``withheld_total`` instead.
        """
        with self._reading() as db:
            empty = {
                "events_total": 0,
                "withheld_total": 0,
                "distinct_tools": 0,
                "date_range": {"first": None, "last": None},
                "per_tool_breakdown": [],
                "rating_distribution": {},
                "total_feedback": 0,
                "recent": [],
                "score_distribution": {"count": 0, "min": None, "max": None},
                "score_scale_distribution": {},
                "opportunities_total": 0,
                "opportunity_decisions": {},
            }
            if db is None:
                return empty
            if tool is not None and has_lone_surrogate(tool):
                return empty

            event_filters: list[str] = []
            event_params: list[object] = []
            if tool is not None:
                event_filters.append("tool = ?")
                event_params.append(tool)
            if since is not None:
                event_filters.append("created_at >= ?")
                event_params.append(since)
            where_sql = (" WHERE " + " AND ".join(event_filters)) if event_filters else ""
            shown_sql = " WHERE " + " AND ".join([*event_filters, _SHOWN_EVENT])

            events_total = db.execute(
                f"SELECT COUNT(*) FROM surfacing_events{shown_sql}", event_params
            ).fetchone()[0]

            # Counted before the zero-events return below: most opportunities
            # are calls that surfaced nothing, so a window can hold them with
            # no event at all. Same ``tool`` / ``since`` filters as the events.
            opportunity_decisions = _fold_unrecognized(
                db.execute(
                    "SELECT gate_decision, COUNT(*) FROM surfacing_opportunities"
                    f"{where_sql} GROUP BY gate_decision ORDER BY gate_decision",
                    event_params,
                ).fetchall(),
                _known_gate_decision,
            )
            # Also before the return: a window can hold only withheld events.
            withheld_total = db.execute(
                "SELECT COUNT(*) FROM surfacing_events WHERE "
                + " AND ".join([*event_filters, "arm = 'withheld'"]),
                event_params,
            ).fetchone()[0]
            opportunities = {
                "opportunities_total": sum(opportunity_decisions.values()),
                "opportunity_decisions": opportunity_decisions,
                "withheld_total": withheld_total,
            }

            if events_total == 0:
                # Still surface feedback with zero events? No — feedback rows
                # without their parent event in the filter range aren't
                # meaningful here. Return empty shape.
                return {**empty, **opportunities}

            distinct_tools = db.execute(
                f"SELECT COUNT(DISTINCT tool) FROM surfacing_events{shown_sql}", event_params
            ).fetchone()[0]

            first, last = db.execute(
                f"SELECT MIN(created_at), MAX(created_at) FROM surfacing_events{shown_sql}",
                event_params,
            ).fetchone()

            # Per-tool: events + average memory_ids length. Average is computed
            # in Python because memory_ids is JSON-encoded and SQLite's JSON1
            # extension isn't universally guaranteed on the shipping wheels.
            # The same pass aggregates the score distribution (count/min/max)
            # for the flat-score tripwire (#560): min == max over a large
            # enough sample means the upstream score channel carries no
            # ranking information. min/max is O(1) memory and is exactly the
            # "all scores equal" predicate — no need to hold the value set.
            rows = db.execute(
                f"SELECT tool, memory_ids, scores, score_scale FROM surfacing_events{shown_sql}",
                event_params,
            ).fetchall()
            per_tool: dict[str, dict[str, float]] = {}
            score_count = 0
            score_min: float | None = None
            score_max: float | None = None
            # Per-event count of the core-reported scale label (#1781). NULL rows
            # (pre-#1781 cores, compose bundles, legacy events) bucket under
            # "unknown" so the distribution always sums to events_total. A
            # label Core sent that STM does not know is counted as
            # "unrecognized" rather than shown (#1090) — including a literal
            # "unknown", which would otherwise merge with the NULL bucket.
            from memtomem_stm.surfacing.mcp_client import render_score_scale

            score_scale_distribution: dict[str, int] = {}
            for tool_name, memory_ids_json, scores_json, score_scale in rows:
                scale_key = (
                    render_score_scale(score_scale)
                    if isinstance(score_scale, str) and score_scale
                    else None
                ) or "unknown"
                score_scale_distribution[scale_key] = score_scale_distribution.get(scale_key, 0) + 1
                n = len(_load_safe_memory_ids(memory_ids_json))
                bucket = per_tool.setdefault(tool_name, {"events": 0, "sum_memory_count": 0})
                bucket["events"] += 1
                bucket["sum_memory_count"] += n
                for score in _load_numeric_scores(scores_json):
                    score_count += 1
                    score_min = score if score_min is None else min(score_min, score)
                    score_max = score if score_max is None else max(score_max, score)

            # Per-tool feedback counts (total + negative) within the same
            # event filter. Powers the AutoTuner readiness signal: with these
            # the formatter can render "feedback N (negative R%)" and decide
            # whether the tool has hit auto_tune_min_samples.
            per_tool_feedback_filter = " AND ".join(f"e.{f}" for f in event_filters)
            per_tool_feedback_where = (
                (" WHERE " + per_tool_feedback_filter) if per_tool_feedback_filter else ""
            )
            feedback_rows = db.execute(
                "SELECT e.tool, f.rating, COUNT(*) FROM surfacing_feedback f "
                "JOIN surfacing_events e ON f.surfacing_id = e.id"
                f"{per_tool_feedback_where} GROUP BY e.tool, f.rating",
                event_params,
            ).fetchall()
            per_tool_feedback: dict[str, dict[str, int]] = {}
            for tool_name, rating, count in feedback_rows:
                bucket_fb = per_tool_feedback.setdefault(
                    tool_name,
                    {"total": 0, "not_relevant": 0, "negative": 0},
                )
                bucket_fb["total"] += count
                if rating == "not_relevant":
                    bucket_fb["not_relevant"] += count
                if rating in _NEGATIVE_FEEDBACK_RATINGS:
                    bucket_fb["negative"] += count

            per_tool_breakdown: list[dict] = [
                {
                    "tool": t,
                    "events": int(b["events"]),
                    "avg_memory_count": round(b["sum_memory_count"] / b["events"], 2)
                    if b["events"]
                    else 0.0,
                    "feedback_count": per_tool_feedback.get(t, {}).get("total", 0),
                    "not_relevant_count": per_tool_feedback.get(t, {}).get("not_relevant", 0),
                    "negative_count": per_tool_feedback.get(t, {}).get("negative", 0),
                }
                for t, b in sorted(per_tool.items(), key=lambda kv: kv[1]["events"], reverse=True)
            ]

            # Feedback ratings JOINed against the same event filter.
            rating_join_filter = " AND ".join(f"e.{f}" for f in event_filters)
            rating_where = (" WHERE " + rating_join_filter) if rating_join_filter else ""
            rating_rows = db.execute(
                "SELECT f.rating, COUNT(*) FROM surfacing_feedback f "
                "JOIN surfacing_events e ON f.surfacing_id = e.id"
                f"{rating_where} GROUP BY f.rating",
                event_params,
            ).fetchall()
            rating_distribution = _fold_unrecognized(rating_rows, _known_rating)
            total_feedback = sum(rating_distribution.values())

            recent: list[dict] = []
            if limit > 0:
                recent_rows = db.execute(
                    f"SELECT created_at, tool, query, memory_ids, scores, score_scale "
                    f"FROM surfacing_events{shown_sql} "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    [*event_params, limit],
                ).fetchall()
                for ts, tool_name, query, memory_ids_json, scores_json, score_scale in recent_rows:
                    memory_ids = _load_safe_memory_ids(memory_ids_json)
                    scores = _load_numeric_scores(scores_json)
                    # #352 part 2: ``query`` is now nullable.
                    # ``cleanup_expired_queries`` clears the column on rows
                    # older than ``query_retention_days`` while preserving
                    # the row itself for stats aggregates, so a SELECT can
                    # legitimately yield ``None`` here. ``len(None)`` would
                    # crash ``stm_surfacing_stats`` once retention has
                    # actually swept anything — render a stable placeholder.
                    # #352 part 3: only the exact digest shape the engine
                    # writes under ``persist_query_text=False``
                    # (``hmac-sha256:<16-hex>``, or ``sha256:<16-hex>`` on a
                    # pre-#1381 row) bypasses the 80-char clip. Prefix-only
                    # matching would misclassify legitimate raw queries that
                    # happen to start with either prefix (e.g. a user-typed
                    # checksum search) and leak unbounded text under the
                    # default config. Raw text — including any such
                    # prefixed user query — keeps the legacy 80-char clip.
                    if query is None:
                        preview = "<expired>"
                    elif _HASHED_QUERY_RE.fullmatch(query):
                        preview = query
                    else:
                        safe_query = escape_lone_surrogates(query)
                        preview = safe_query if len(safe_query) <= 80 else safe_query[:77] + "..."
                    recent.append(
                        {
                            "ts": ts,
                            "tool": tool_name,
                            "query_preview": preview,
                            "memory_ids": memory_ids,
                            "scores": scores,
                            "score_scale": (
                                escape_lone_surrogates(score_scale)
                                if isinstance(score_scale, str)
                                else score_scale
                            ),
                        }
                    )

            return {
                "events_total": events_total,
                "distinct_tools": distinct_tools,
                "date_range": {"first": first, "last": last},
                "per_tool_breakdown": per_tool_breakdown,
                "rating_distribution": rating_distribution,
                "total_feedback": total_feedback,
                "recent": recent,
                "score_distribution": {"count": score_count, "min": score_min, "max": score_max},
                "score_scale_distribution": score_scale_distribution,
                **opportunities,
            }

    # ── Cross-session dedup ────────────────────────────────────────────

    def mark_surfaced(self, memory_ids: list[str]) -> None:
        """Record memory IDs as surfaced for cross-session dedup."""
        if self._db is None or not memory_ids:
            return
        for index, memory_id in enumerate(memory_ids):
            require_utf8_identifier(memory_id, f"memory_ids[{index}]")
        now = time.time()
        with self._lock:
            db = self._db
            if db is None:
                return
            for mid in memory_ids:
                db.execute(
                    "INSERT INTO seen_memories (memory_id, first_seen_at, last_seen_at, seen_count) "
                    "VALUES (?, ?, ?, 1) "
                    "ON CONFLICT(memory_id) DO UPDATE SET "
                    "last_seen_at = excluded.last_seen_at, "
                    "seen_count = seen_count + 1",
                    (mid, now, now),
                )
            db.commit()

    def get_seen_ids(self, ttl_seconds: float) -> set[str]:
        """Return memory IDs surfaced within the TTL window."""
        with self._read_lock:
            db = self._read_db
            if db is None:
                return set()
            cutoff = time.time() - ttl_seconds
            rows = db.execute(
                "SELECT memory_id FROM seen_memories WHERE last_seen_at >= ?", (cutoff,)
            ).fetchall()
            return {r[0] for r in rows}

    def cleanup_expired(self, ttl_seconds: float) -> int:
        """Delete seen_memories entries older than TTL. Returns count deleted."""
        if self._db is None:
            return 0
        cutoff = time.time() - ttl_seconds
        with self._lock:
            db = self._db
            if db is None:
                return 0
            cursor = db.execute("DELETE FROM seen_memories WHERE last_seen_at < ?", (cutoff,))
            db.commit()
            return cursor.rowcount

    def cleanup_expired_queries(self, retention_seconds: float) -> int:
        """Null out ``surfacing_events.query`` on rows older than the
        retention window. The row itself is preserved so aggregate counts
        in ``stm_surfacing_stats`` stay accurate; only the user-derived
        query text is cleared. Returns the number of rows actually
        updated (``query IS NOT NULL`` before the sweep). Issue #352
        part 2."""
        if self._db is None or retention_seconds <= 0:
            return 0
        cutoff = time.time() - retention_seconds
        with self._lock:
            db = self._db
            if db is None:
                return 0
            cursor = db.execute(
                "UPDATE surfacing_events SET query = NULL "
                "WHERE created_at < ? AND query IS NOT NULL",
                (cutoff,),
            )
            db.commit()
            return cursor.rowcount

    def delete_events_older_than(self, retention_seconds: float) -> int:
        """Delete ``surfacing_events`` (and their ``surfacing_feedback``) rows
        older than the retention window. Returns the number of event rows
        deleted (#584).

        Unlike :meth:`cleanup_expired_queries`, which only nulls the query
        column and keeps the row for aggregates, this bounds the table so
        :meth:`get_stats` cannot full-scan an unbounded history on the event
        loop. The rows that reference events by ``surfacing_id`` — feedback and
        memory paths — are removed first, then the events, in one transaction.
        ``<= 0`` disables deletion."""
        if self._db is None or retention_seconds <= 0:
            return 0
        cutoff = time.time() - retention_seconds
        with self._lock:
            db = self._db
            if db is None:
                return 0
            try:
                db.execute(
                    "DELETE FROM surfacing_feedback WHERE surfacing_id IN "
                    "(SELECT id FROM surfacing_events WHERE created_at < ?)",
                    (cutoff,),
                )
                # Memory paths carry no timestamp of their own: they go with the
                # event they describe, and must go first, while the subquery can
                # still find it.
                db.execute(
                    "DELETE FROM surfacing_memory_paths WHERE surfacing_id IN "
                    "(SELECT id FROM surfacing_events WHERE created_at < ?)",
                    (cutoff,),
                )
                # Opportunities age by their own timestamp, not their event's.
                db.execute("DELETE FROM surfacing_opportunities WHERE created_at < ?", (cutoff,))
                cursor = db.execute("DELETE FROM surfacing_events WHERE created_at < ?", (cutoff,))
                db.commit()
            except Exception:
                # Without this a failure after the first DELETE leaves the
                # earlier ones pending, and the next unrelated write commits a
                # partial sweep.
                self._abandon_transaction(db, "stats retention")
                raise
            return cursor.rowcount

    def _get_tool_rating_ratio(
        self,
        tool: str | None,
        ratings: tuple[str, ...],
        min_samples: int,
    ) -> float | None:
        # AutoTuner-facing ratios count only feedback earned on RRF or
        # unstamped surfacings: the tuner moves a threshold drawn on the RRF
        # scale, and ratings earned on a scale-gated (pass-all) batch measure a
        # different filtering policy on a different scale. The LEFT JOIN +
        # IS NULL keeps two row classes counting as before: events rows with
        # no reported scale, and orphaned feedback whose events row was aged
        # out by retention.
        with self._reading() as db:
            scale_pred = "(e.score_scale IS NULL OR e.score_scale = 'rrf')"
            if db is None:
                return None
            if tool is not None and has_lone_surrogate(tool):
                return None

            placeholders = ", ".join("?" for _ in ratings)
            if tool is not None:
                total = db.execute(
                    "SELECT COUNT(*) FROM surfacing_feedback f "
                    "JOIN surfacing_events e ON f.surfacing_id = e.id "
                    f"WHERE e.tool = ? AND {scale_pred}",
                    (tool,),
                ).fetchone()[0]
                if total < min_samples:
                    return None
                matching = db.execute(
                    "SELECT COUNT(*) FROM surfacing_feedback f "
                    "JOIN surfacing_events e ON f.surfacing_id = e.id "
                    f"WHERE e.tool = ? AND {scale_pred} AND f.rating IN ({placeholders})",
                    (tool, *ratings),
                ).fetchone()[0]
            else:
                total = db.execute(
                    "SELECT COUNT(*) FROM surfacing_feedback f "
                    "LEFT JOIN surfacing_events e ON f.surfacing_id = e.id "
                    f"WHERE {scale_pred}",
                ).fetchone()[0]
                if total < min_samples:
                    return None
                matching = db.execute(
                    "SELECT COUNT(*) FROM surfacing_feedback f "
                    "LEFT JOIN surfacing_events e ON f.surfacing_id = e.id "
                    f"WHERE {scale_pred} AND f.rating IN ({placeholders})",
                    ratings,
                ).fetchone()[0]
            return matching / total if total > 0 else 0.0

    def get_tool_negative_ratio(self, tool: str | None, min_samples: int = 20) -> float | None:
        """Return ratio of negative feedback. None if insufficient samples.

        Negative feedback is ``not_relevant`` or ``already_known``. If tool is
        None, returns the global ratio across all tools (used as a cold-start
        fallback when a specific tool has too few samples).
        """
        return self._get_tool_rating_ratio(tool, _NEGATIVE_FEEDBACK_RATINGS, min_samples)

    def get_tool_not_relevant_ratio(self, tool: str | None, min_samples: int = 20) -> float | None:
        """Return ratio of not_relevant feedback. None if insufficient samples.

        If tool is None, returns the global ratio across all tools (used
        as a cold-start fallback when a specific tool has too few samples).
        """
        return self._get_tool_rating_ratio(tool, ("not_relevant",), min_samples)

    def get_tool_helpful_ratio(self, tool: str | None, min_samples: int = 20) -> float | None:
        """Return ratio of ``helpful`` feedback. None if insufficient samples.

        Strictly counts the explicit positive signal — ``partially_helpful``
        is intentionally excluded so a tool whose feedback is mostly
        "useful context but not directly used" does not pull
        ``min_score`` down. Mirrors :meth:`get_tool_negative_ratio` for
        symmetric AutoTuner band checks after #353 part 2.
        """
        return self._get_tool_rating_ratio(tool, ("helpful",), min_samples)

    # ── AutoTuner persistence ──────────────────────────────────────────

    def load_adjustments(self) -> dict[str, float]:
        """Return persisted per-tool min_score adjustments.

        Lets ``AutoTuner`` resume after a process restart instead of
        losing every tuning decision the moment the server bounces.
        Returns ``{}`` when the store is closed or empty.
        """
        with self._read_lock:
            db = self._read_db
            if db is None:
                return {}
            rows = db.execute("SELECT tool, min_score FROM auto_tune_adjustments").fetchall()
            return {tool: score for tool, score in rows}

    def save_adjustment(self, tool: str, min_score: float) -> None:
        """Upsert one per-tool min_score adjustment."""
        if self._db is None:
            return
        require_utf8_identifier(tool, "tool")
        with self._lock:
            db = self._db
            if db is None:
                return
            db.execute(
                "INSERT INTO auto_tune_adjustments (tool, min_score, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(tool) DO UPDATE SET "
                "min_score = excluded.min_score, "
                "updated_at = excluded.updated_at",
                (tool, min_score, time.time()),
            )
            db.commit()

    def get_per_tool_feedback_counts(self) -> dict[str, int]:
        """Return total feedback rows per tool, ignoring any time window.

        Mirrors what ``AutoTuner.maybe_adjust`` actually sees — the tuner
        decides readiness from the full feedback history, not from any
        ``since`` window an operator passes to ``stm_surfacing_stats``.
        Used by the server formatter to compute "auto-tune ready" /
        "need N more" labels that don't contradict the tuner just because
        the stats query is windowed.

        Returns ``{}`` when the store is closed.
        """
        with self._read_lock:
            db = self._read_db
            if db is None:
                return {}
            rows = db.execute(
                "SELECT e.tool, COUNT(*) FROM surfacing_feedback f "
                "JOIN surfacing_events e ON f.surfacing_id = e.id "
                "WHERE (e.score_scale IS NULL OR e.score_scale = 'rrf') "
                "GROUP BY e.tool"
            ).fetchall()
            return {tool: count for tool, count in rows}
