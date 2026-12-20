#!/usr/bin/env python3
"""Offline extractor for the surfacing holdout trial.

The holdout (``surfacing.holdout_rate``) randomly withholds a share of hook
injections and records the assignment on the event row. Whether showing the
block changed what the agent did next can only be read from the host's own
transcripts, which Claude Code prunes after ``cleanupPeriodDays`` (default 30).
This script copies what the trial's analysis needs, while it still exists, into
a separate pseudonymous database::

    uv run python scripts/stm_trial.py                 # daily, from launchd/cron
    uv run python scripts/stm_trial.py --freeze --holdout-rate 0.2 --target 6225
    uv run python scripts/stm_trial.py --status        # progress; never an outcome
    uv run python scripts/stm_trial.py --preflight     # the analysis checks; never an outcome
    (umask 077; set -o noclobber; uv run python scripts/stm_trial.py --analyze > ~/analysis.json)
    uv run python scripts/stm_trial.py --replay ~/analysis.json
    uv run python scripts/stm_trial.py --purge --yes   # after the report

Every id, path and text item is stored as a keyed hash under the HMAC key in
``stm_feedback.db`` (read-only here; the key is never copied), with paths and
4-grams hashed by :mod:`memtomem_stm.surfacing.grams` exactly as collection
hashes them. Extraction is incremental per transcript file (transcripts are
append-only; a file that shrank or whose first line changed is halted, never
re-extracted) and idempotent. ``--freeze`` ends the burn-in by writing the trial
record with the frozen snippet stoplist; ``--status`` reports progress toward the
frozen target without reading any outcome; ``--purge`` deletes the database.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import platform
import re
import shlex
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from memtomem_stm.surfacing.feedback_store import load_hmac_key
from memtomem_stm.surfacing.grams import (
    _PLATFORM_CASEFOLD,
    fully_qualified,
    gram_hashes,
    keyed_hash,
    path_key,
    unsanitize,
)
from memtomem_stm.surfacing.trial import (
    Assignment,
    EventFacts,
    InjectionRecord,
    Ledger,
    LedgerEntry,
    MemoryRow,
    Outcome,
    OutputRecord,
    event_facts,
    resolve,
)
from memtomem_stm.surfacing.trial_analysis import (
    ARMS,
    BOOTSTRAP_REPS,
    StreamCounts,
    aggregate,
    coverage_gaps,
    derived,
    descriptive,
    export_document,
    parse_export,
    stream_indices,
)

WINDOW_ENTRIES = 12
"""``n``: the Y1 window length in ledger entries, frozen into the trial record."""

WINDOW_SECONDS = 600
"""``t``: the Y1 / Y2 time bound in seconds, frozen into the trial record."""

DEFAULT_TRIAL_DB = Path("~/.memtomem/stm_trial.db")
DEFAULT_FEEDBACK_DB = Path("~/.memtomem/stm_feedback.db")
DEFAULT_PROJECTS_DIR = Path("~/.claude/projects")
DEFAULT_CLAUDE_SETTINGS = Path("~/.claude/settings.json")
DEFAULT_CLEANUP_PERIOD_DAYS = 30
DEFAULT_STATS_RETENTION_DAYS = 90
STALE_RUN_SECONDS = 7 * 86400
BURN_IN_MIN_DAYS = 7.0
BURN_IN_MIN_EVENTS = 500

CANONICAL_TOOLS = {"Read": "read", "Grep": "grep", "Glob": "glob", "Bash": "shell"}
"""Claude's native names for the tools the STM hook surfaces on (the
``READLIKE_SURFACE_TOOLS`` of the hook adapter). Only these are entries."""

SURFACED_OPEN = "<surfaced-memories>"
SURFACED_CLOSE = "</surfaced-memories>"
_SURFACING_ID_RE = re.compile(r"_surfacing_id: ([0-9a-f]{16})_")
_TIMESTAMP_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
_REDIRECT_CHARS = "<>|&;()"
_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?$")
_PATTERN_SPLIT_RE = re.compile(r"[/\s*?\[\]{}()|^$+,!]+")
_LABEL_RE = re.compile(r"^[A-Za-z0-9_:]{1,64}$")
_SUBAGENT_RE = re.compile(r"^agent-(.+)\.jsonl$")
BATCH_BYTES = 16 << 20
"""Bytes of complete lines parsed and committed at a time per transcript."""
_HEAD_LINE_LIMIT = 1 << 20
"""The first line is the rewrite tripwire; a longer one is only hashed up to this."""
_SIDECARS = ("-journal", "-wal", "-shm")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger (
    stream_key TEXT NOT NULL, ordinal INTEGER NOT NULL, record_key TEXT,
    call_key TEXT NOT NULL, message_key TEXT, tool TEXT NOT NULL,
    eligible INTEGER NOT NULL, ok INTEGER, ts REAL,
    PRIMARY KEY (stream_key, call_key, ordinal));
CREATE TABLE IF NOT EXISTS entry_paths (
    stream_key TEXT NOT NULL, ordinal INTEGER NOT NULL, call_key TEXT NOT NULL,
    paths BLOB NOT NULL, patterns BLOB NOT NULL,
    PRIMARY KEY (stream_key, call_key, ordinal));
CREATE TABLE IF NOT EXISTS output_grams (
    stream_key TEXT NOT NULL, ordinal INTEGER NOT NULL, record_key TEXT, ts REAL,
    grams BLOB NOT NULL, PRIMARY KEY (stream_key, ordinal));
CREATE TABLE IF NOT EXISTS injection_grams (
    stream_key TEXT NOT NULL, ordinal INTEGER NOT NULL, record_key TEXT, call_key TEXT,
    ts REAL, event_key TEXT, header_sha256 TEXT NOT NULL, stm_wrapped INTEGER NOT NULL,
    grams BLOB NOT NULL, PRIMARY KEY (stream_key, ordinal));
CREATE TABLE IF NOT EXISTS assignments (
    event_key TEXT PRIMARY KEY, created_at REAL NOT NULL, stream_key TEXT, call_key TEXT,
    id_advertised INTEGER, header_digest TEXT, arm TEXT NOT NULL, holdout_rate REAL,
    injected_chars INTEGER, memory_keys TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS assignment_memories (
    event_key TEXT NOT NULL, memory_key TEXT NOT NULL, eligible INTEGER NOT NULL,
    path_hash_lexical TEXT, dir_hashes TEXT, basename_hash TEXT, snippet_grams TEXT NOT NULL,
    PRIMARY KEY (event_key, memory_key));
CREATE TABLE IF NOT EXISTS assignment_opportunities (
    opportunity_key TEXT PRIMARY KEY, event_key TEXT, arm TEXT NOT NULL, holdout_rate REAL,
    gate_decision TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS streams (
    stream_key TEXT PRIMARY KEY, is_subagent INTEGER NOT NULL, first_ts REAL, newest_ts REAL,
    bytes_read INTEGER NOT NULL DEFAULT 0, lines_read INTEGER NOT NULL DEFAULT 0,
    head_mac TEXT, halted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS coverage (
    run_id INTEGER PRIMARY KEY, started_at REAL NOT NULL, ended_at REAL,
    files_read INTEGER, files_skipped INTEGER, files_halted INTEGER,
    cleanup_period_days INTEGER NOT NULL, stats_retention_days INTEGER NOT NULL,
    key_fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS coverage_streams (
    run_id INTEGER NOT NULL, stream_key TEXT NOT NULL, newest_ts REAL,
    PRIMARY KEY (run_id, stream_key));
CREATE TABLE IF NOT EXISTS trial_record (
    id INTEGER PRIMARY KEY CHECK (id = 1), stoplist BLOB NOT NULL, stoplist_sha256 TEXT NOT NULL,
    stoplist_size INTEGER NOT NULL, burnin_start REAL NOT NULL, burnin_end REAL NOT NULL,
    burnin_events INTEGER NOT NULL, n INTEGER NOT NULL, t INTEGER NOT NULL,
    holdout_rate REAL NOT NULL, target_count INTEGER NOT NULL, key_fingerprint TEXT NOT NULL,
    frozen_at REAL NOT NULL);
"""

_DATA_TABLES = (
    "ledger",
    "entry_paths",
    "output_grams",
    "injection_grams",
    "assignments",
    "assignment_memories",
    "assignment_opportunities",
    "streams",
    "coverage",
    "coverage_streams",
    "trial_record",
)


class TrialError(RuntimeError):
    """A refusal: the run stops without writing anything further."""


def _warn(message: str) -> None:
    print(f"stm_trial: warning: {message}", file=sys.stderr)


# ── hashing helpers ───────────────────────────────────────────────────


def key_fingerprint(key: bytes) -> str:
    """First eight bytes of the key's SHA-256, as 16 hex chars."""
    return hashlib.sha256(key).digest()[:8].hex()


def pack_grams(grams: Iterable[str]) -> bytes:
    """A set of keyed hashes (grams or paths) as sorted, concatenated 16-byte digests."""
    return b"".join(bytes.fromhex(g) for g in sorted(set(grams)))


def unpack_grams(blob: bytes) -> list[str]:
    return [blob[i : i + 16].hex() for i in range(0, len(blob), 16)]


def stream_key(session_id: str, agent_id: str | None, key: bytes) -> str:
    """``HMAC(session_id + "/" + agent_id)``, the agent id empty for a main file."""
    return keyed_hash(f"{session_id}/{agent_id or ''}", key)


def _bytes_mac(data: bytes, key: bytes) -> str:
    return hmac.new(key, data, hashlib.sha256).digest()[:16].hex()


# ── entry paths ───────────────────────────────────────────────────────


def _expand_home(token: str) -> str:
    """Expand a bare ``~`` or ``~/…`` from ``$HOME`` only.

    ``~user`` is left alone: expanding it consults the account database, which
    collection avoids for the same reason (``grams.path_key``).
    """
    if token == "~" or token.startswith("~/"):
        home = os.environ.get("HOME")
        if home:
            return home + token[1:]
    return token


def _lexical(
    token: str, base: str | None, casefold: bool, pathmod: ModuleType = os.path
) -> str | None:
    token = _expand_home(token)
    if not token:
        return None
    # Collection keys only fully qualified sources (``grams.eligible_source``),
    # so without a base the same rule decides, on every Python version.
    if base is None and not fully_qualified(token, pathmod=pathmod):
        return None
    return path_key(token, cwd=base, pathmod=pathmod, casefold=casefold)


def _bash_paths(
    command: str, cwd: str | None, casefold: bool, pathmod: ModuleType = os.path
) -> set[str]:
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    # Known limit: `cd` options (`cd -P dir`) are not parsed; 0 of 51,687
    # cd-bearing Bash commands in the transcripts measured here used one.
    # A token resolves against cwd and every cd target *earlier* in the command
    # (cumulative, as the shell applies them); a cd after it cannot have moved it,
    # and a cd's own target resolves against the directories before that cd.
    bases: list[str | None] = [cwd]
    current = cwd
    out: set[str] = set()
    for index, token in enumerate(tokens):
        pieces = {token}
        for piece in token.split("="):
            piece = piece.strip(_REDIRECT_CHARS)
            pieces |= {piece, _LINE_SUFFIX_RE.sub("", piece)}
        for piece in pieces:
            for base in bases:
                lexical = _lexical(piece, base, casefold, pathmod)
                if lexical is not None:
                    out.add(lexical)
        if index == 0 or tokens[index - 1] != "cd":
            continue
        target = _expand_home(token.strip(_REDIRECT_CHARS))
        if not target or target == "-":
            continue
        if fully_qualified(target, pathmod=pathmod):
            current = pathmod.normpath(target)
        elif current is not None:
            # A rooted `\dir` on Windows is joined, so it keeps `current`'s drive.
            current = pathmod.normpath(pathmod.join(current, target))
        if current is not None and current not in bases:
            bases.append(current)
    return out


def _pattern_tokens(tool_input: dict[str, Any], casefold: bool) -> set[str]:
    text = f"{tool_input.get('pattern') or ''} {tool_input.get('glob') or ''}"
    if casefold:
        text = text.lower()
    return {t.replace("\\.", ".") for t in _PATTERN_SPLIT_RE.split(text) if t}


def entry_path_keys(
    tool: str,
    tool_input: dict[str, Any],
    cwd: str | None,
    *,
    casefold: bool,
    pathmod: ModuleType = os.path,
) -> tuple[set[str], set[str]]:
    """The lexical path keys and Grep/Glob pattern tokens of one entry's input.

    Returned unhashed so they can be tested; the extractor hashes both.
    *pathmod* is injectable so the Windows rules can be tested on any OS.
    """
    paths: set[str] = set()
    patterns: set[str] = set()
    if tool == "read":
        value = tool_input.get("file_path")
        if isinstance(value, str):
            lexical = _lexical(value, cwd, casefold, pathmod)
            if lexical is not None:
                paths.add(lexical)
    elif tool in ("grep", "glob"):
        value = tool_input.get("path")
        target = value if isinstance(value, str) and value else cwd
        if target is not None:
            lexical = _lexical(target, cwd, casefold, pathmod)
            if lexical is not None:
                paths.add(lexical)
        patterns = _pattern_tokens(tool_input, casefold)
    elif tool == "shell":
        value = tool_input.get("command")
        if isinstance(value, str):
            paths = _bash_paths(value, cwd, casefold, pathmod)
    return paths, patterns


# ── injections ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Injection:
    event_id: str | None
    header_sha256: str
    stm_wrapped: bool
    text: str
    """The text the grams are taken from (unsanitized when STM wrote it)."""


def parse_injection(content: Any) -> Injection:
    """Classify one ``hook_additional_context`` record's content."""
    if isinstance(content, list):
        text = "\n".join(item for item in content if isinstance(item, str))
    elif isinstance(content, str):
        text = content
    else:
        text = ""
    wrapped = text.startswith(SURFACED_OPEN)
    inner = text
    if wrapped:
        inner = text[len(SURFACED_OPEN) :]
        # exactly the wrapper's own separator: an empty section_header is a
        # real (empty) first line, and collection hashed it as one
        inner = inner[1:] if inner.startswith("\n") else inner
        close = inner.rfind(SURFACED_CLOSE)
        if close != -1:
            inner = inner[:close].rstrip("\n")
    first_line = inner.split("\n", 1)[0]
    header = hashlib.sha256(first_line.encode("utf-8", errors="surrogatepass")).hexdigest()
    match = _SURFACING_ID_RE.search(inner)
    return Injection(
        event_id=match.group(1) if match else None,
        header_sha256=header,
        stm_wrapped=wrapped,
        text=unsanitize(inner) if wrapped else inner,
    )


# ── transcripts ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Transcript:
    path: Path
    session_id: str
    agent_id: str | None


def discover(projects_dir: Path) -> tuple[list[Transcript], int]:
    """Main files ``<proj>/<sid>.jsonl`` and ``<proj>/<sid>/subagents/agent-<aid>.jsonl``.

    Returns the transcripts and the number of other ``.jsonl`` files skipped.
    """
    found: list[Transcript] = []
    skipped = 0
    if not projects_dir.is_dir():
        return found, skipped
    for path in sorted(projects_dir.rglob("*.jsonl")):
        rel = path.relative_to(projects_dir).parts
        if len(rel) == 2:
            found.append(Transcript(path, path.stem, None))
            continue
        match = _SUBAGENT_RE.match(rel[-1]) if len(rel) == 4 else None
        if match and rel[2] == "subagents":
            found.append(Transcript(path, rel[1], match.group(1)))
            continue
        skipped += 1
    return found, skipped


def _parse_ts(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


@dataclass
class _FileBatch:
    ledger: list[tuple[object, ...]] = field(default_factory=list)
    entry_paths: list[tuple[object, ...]] = field(default_factory=list)
    output_grams: list[tuple[object, ...]] = field(default_factory=list)
    injections: list[tuple[object, ...]] = field(default_factory=list)
    results: list[tuple[int, str]] = field(default_factory=list)
    first_ts: float | None = None
    newest_ts: float | None = None

    def saw(self, ts: float | None) -> None:
        if ts is None:
            return
        self.first_ts = ts if self.first_ts is None else min(self.first_ts, ts)
        self.newest_ts = ts if self.newest_ts is None else max(self.newest_ts, ts)


def _parse_line(
    line: bytes, ordinal: int, skey: str, key: bytes, casefold: bool, batch: _FileBatch
) -> None:
    stamp = _TIMESTAMP_RE.search(line)
    if stamp is not None:
        batch.saw(_parse_ts(stamp.group(1).decode("utf-8", "replace")))
    if not (
        b'"assistant"' in line or b'"tool_result"' in line or b"hook_additional_context" in line
    ):
        return
    try:
        record = json.loads(line)
    except ValueError:
        return
    if not isinstance(record, dict):
        return
    ts = _parse_ts(record.get("timestamp"))
    uuid = record.get("uuid")
    record_key = keyed_hash(uuid, key) if isinstance(uuid, str) else None
    attachment = record.get("attachment")
    if isinstance(attachment, dict) and attachment.get("type") == "hook_additional_context":
        injection = parse_injection(attachment.get("content"))
        tool_use_id = attachment.get("toolUseID")
        batch.injections.append(
            (
                skey,
                ordinal,
                record_key,
                keyed_hash(tool_use_id, key) if isinstance(tool_use_id, str) else None,
                ts,
                keyed_hash(injection.event_id, key) if injection.event_id else None,
                injection.header_sha256,
                int(injection.stm_wrapped),
                pack_grams(gram_hashes(injection.text, key)),
            )
        )
        return
    message = record.get("message")
    if not isinstance(message, dict):
        return
    content = message.get("content")
    if not isinstance(content, list):
        return
    if record.get("type") == "user":
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                call = block.get("tool_use_id")
                if isinstance(call, str):
                    ok = 0 if block.get("is_error") is True else 1
                    batch.results.append((ok, keyed_hash(call, key)))
        return
    if record.get("type") != "assistant":
        return
    message_id = message.get("id")
    message_key = keyed_hash(message_id, key) if isinstance(message_id, str) else None
    cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else None
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            raw_input = block.get("input")
            tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
            parts.append(json.dumps(tool_input, ensure_ascii=False))
            call = block.get("id")
            if not isinstance(call, str):
                continue
            call_key = keyed_hash(call, key)
            name = block.get("name")
            tool = CANONICAL_TOOLS.get(name, "other") if isinstance(name, str) else "other"
            eligible = tool != "other"
            batch.ledger.append(
                (skey, ordinal, record_key, call_key, message_key, tool, int(eligible), ts)
            )
            if eligible:
                paths, patterns = entry_path_keys(tool, tool_input, cwd, casefold=casefold)
                batch.entry_paths.append(
                    (
                        skey,
                        ordinal,
                        call_key,
                        pack_grams(keyed_hash(lexical, key) for lexical in paths),
                        pack_grams(keyed_hash(token, key) for token in patterns),
                    )
                )
    if parts:
        batch.output_grams.append(
            # per block: a 4-gram never spans two blocks (or a text and a tool input)
            (
                skey,
                ordinal,
                record_key,
                ts,
                pack_grams(g for p in parts for g in gram_hashes(p, key)),
            )
        )


# ── database ──────────────────────────────────────────────────────────


def _restrict_mode(path: Path) -> None:
    for candidate in (path, *(Path(f"{path}{suffix}") for suffix in _SIDECARS)):
        if candidate.exists():
            os.chmod(candidate, 0o600)


def open_trial_db(path: Path) -> sqlite3.Connection:
    """Open (creating, mode 0600) the trial DB; existing files are narrowed to 0600."""
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    _restrict_mode(path)
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA busy_timeout = 5000")
    db.executescript(_SCHEMA)
    return db


def _has_data(db: sqlite3.Connection) -> bool:
    return any(
        db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
        for table in _DATA_TABLES
    )


def pin_key(db: sqlite3.Connection, key: bytes) -> str:
    """Pin the key fingerprint before anything keyed is stored; refuse a different key."""
    fingerprint = key_fingerprint(key)
    row = db.execute("SELECT value FROM meta WHERE name = 'key_fingerprint'").fetchone()
    if row is not None:
        if row[0] != fingerprint:
            raise TrialError(
                f"HMAC key fingerprint changed ({row[0]} pinned, {fingerprint} now); "
                "the trial DB cannot mix hashes from two keys"
            )
        return fingerprint
    if _has_data(db):
        raise TrialError("trial DB holds extracted rows but no key fingerprint pin")
    db.execute("INSERT INTO meta (name, value) VALUES ('key_fingerprint', ?)", (fingerprint,))
    return fingerprint


def _cleanup_period_days(settings_path: Path) -> int:
    try:
        data = json.loads(settings_path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_CLEANUP_PERIOD_DAYS
    value = data.get("cleanupPeriodDays") if isinstance(data, dict) else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_CLEANUP_PERIOD_DAYS


def _stats_retention_days() -> int:
    try:
        from memtomem_stm.config import STMConfig

        return int(STMConfig().surfacing.stats_retention_days)
    except Exception as exc:  # a broken local config must not stop the daily run
        _warn(f"could not read stats_retention_days ({type(exc).__name__}); assuming 90")
        return DEFAULT_STATS_RETENTION_DAYS


def _next_lines(handle: Any, limit: int) -> tuple[list[bytes], int]:
    """The complete lines in the next *limit* bytes (or the one longer line there).

    Returns the lines and the bytes they span; ``([], 0)`` when only a partial
    line (one still being written) remains.
    """
    chunk = handle.read(limit)
    end = chunk.rfind(b"\n")
    if end == -1 and len(chunk) == limit:
        chunk += handle.readline()  # one line longer than the batch: take it whole
        end = chunk.rfind(b"\n")
    if end == -1:
        return [], 0
    return chunk[:end].split(b"\n"), end + 1


def _head_mac(handle: Any, key: bytes) -> str | None:
    """MAC of the first line, or of its first ``_HEAD_LINE_LIMIT`` bytes when longer.

    ``None`` only while that first line is shorter and still unterminated, since
    its bytes can still grow; once written, an append-only file never changes them.
    """
    head = handle.readline(_HEAD_LINE_LIMIT)
    if head.endswith(b"\n") or len(head) == _HEAD_LINE_LIMIT:
        return _bytes_mac(head, key)
    return None


def _commit_batch(
    db: sqlite3.Connection,
    transcript: Transcript,
    skey: str,
    run_id: int,
    batch: _FileBatch,
    position: tuple[int, int],
    head_mac: str | None,
) -> None:
    db.execute("BEGIN IMMEDIATE")
    try:
        db.executemany(
            "INSERT OR IGNORE INTO ledger (stream_key, ordinal, record_key, call_key, "
            "message_key, tool, eligible, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            batch.ledger,
        )
        db.executemany(
            "INSERT OR IGNORE INTO entry_paths VALUES (?, ?, ?, ?, ?)", batch.entry_paths
        )
        db.executemany(
            "INSERT OR IGNORE INTO output_grams VALUES (?, ?, ?, ?, ?)", batch.output_grams
        )
        db.executemany(
            "INSERT OR IGNORE INTO injection_grams VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            batch.injections,
        )
        db.executemany(
            "UPDATE ledger SET ok = ? WHERE stream_key = ? AND call_key = ?",
            [(ok, skey, call_key) for ok, call_key in batch.results],
        )
        db.execute(
            "INSERT INTO streams (stream_key, is_subagent, first_ts, newest_ts, bytes_read, "
            "lines_read, head_mac) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (stream_key) DO UPDATE SET "
            "first_ts = CASE WHEN first_ts IS NULL OR excluded.first_ts < first_ts "
            "THEN COALESCE(excluded.first_ts, first_ts) ELSE first_ts END, "
            "newest_ts = CASE WHEN newest_ts IS NULL OR excluded.newest_ts > newest_ts "
            "THEN COALESCE(excluded.newest_ts, newest_ts) ELSE newest_ts END, "
            "bytes_read = excluded.bytes_read, lines_read = excluded.lines_read, "
            "head_mac = COALESCE(head_mac, excluded.head_mac)",
            (
                skey,
                int(transcript.agent_id is not None),
                batch.first_ts,
                batch.newest_ts,
                position[0],
                position[1],
                head_mac,
            ),
        )
        db.execute(
            "INSERT OR REPLACE INTO coverage_streams (run_id, stream_key, newest_ts) "
            "VALUES (?, ?, (SELECT newest_ts FROM streams WHERE stream_key = ?))",
            (run_id, skey, skey),
        )
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def _extract_file(
    db: sqlite3.Connection,
    transcript: Transcript,
    run_id: int,
    key: bytes,
    casefold: bool,
    batch_bytes: int | None = None,
) -> str:
    """Extract one file's new complete lines. Returns ``read``, ``halted`` or ``unchanged``.

    Lines are parsed and committed in batches of about *batch_bytes*, each with
    its resume offset, so memory stays bounded however much the file grew.
    """
    skey = stream_key(transcript.session_id, transcript.agent_id, key)
    row = db.execute(
        "SELECT bytes_read, lines_read, head_mac, halted FROM streams WHERE stream_key = ?",
        (skey,),
    ).fetchone()
    bytes_read, lines_read, head_mac, halted = row if row is not None else (0, 0, None, 0)
    if halted:
        return "halted"
    read_any = False
    try:
        with open(transcript.path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            current_head = _head_mac(handle, key)
            if size < bytes_read or (head_mac is not None and current_head != head_mac):
                _warn(f"transcript rewritten, halting its stream: {transcript.path.name}")
                db.execute("UPDATE streams SET halted = 1 WHERE stream_key = ?", (skey,))
                return "halted"
            handle.seek(bytes_read)
            while bytes_read < size:
                lines, consumed = _next_lines(handle, batch_bytes or BATCH_BYTES)
                if not lines:
                    break
                batch = _FileBatch()
                for offset, line in enumerate(lines):
                    _parse_line(line, lines_read + offset, skey, key, casefold, batch)
                bytes_read += consumed
                lines_read += len(lines)
                handle.seek(bytes_read)
                _commit_batch(
                    db, transcript, skey, run_id, batch, (bytes_read, lines_read), current_head
                )
                read_any = True
    except OSError as exc:
        _warn(f"cannot read {transcript.path.name}: {exc}")
    return "read" if read_any else "unchanged"


def _opt_key(value: object, key: bytes) -> str | None:
    return keyed_hash(value, key) if isinstance(value, str) and value else None


def copy_assignments(db: sqlite3.Connection, feedback_db: Path, key: bytes) -> int:
    """Copy every drawn event, its memory rows and drawn opportunities, keyed.

    Read in one read transaction on a ``mode=ro`` connection, so an event and
    its memory rows (written in one transaction by the store) are seen together.
    """
    resolved = feedback_db.expanduser().resolve()
    with closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)) as src:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {str(r[1]) for r in src.execute("PRAGMA table_info('surfacing_events')")}
        if "arm" not in columns:
            return 0
        src.execute("BEGIN")
        events = src.execute(
            "SELECT id, created_at, tool_use_id, host_session_id, host_agent_id, id_advertised, "
            "header_digest, arm, holdout_rate, injected_chars, memory_ids "
            "FROM surfacing_events WHERE arm IS NOT NULL"
        ).fetchall()
        memories = (
            src.execute(
                "SELECT p.surfacing_id, p.memory_id, p.eligible, p.path_hash_lexical, "
                "p.dir_hashes, p.basename_hash, p.snippet_grams FROM surfacing_memory_paths p "
                "JOIN surfacing_events e ON e.id = p.surfacing_id WHERE e.arm IS NOT NULL"
            ).fetchall()
            if "surfacing_memory_paths" in tables
            else []
        )
        opp_columns = {
            str(r[1]) for r in src.execute("PRAGMA table_info('surfacing_opportunities')")
        }
        opportunities = (
            src.execute(
                "SELECT id, surfacing_id, arm, holdout_rate, gate_decision, created_at "
                "FROM surfacing_opportunities WHERE arm IS NOT NULL"
            ).fetchall()
            if "arm" in opp_columns
            else []
        )
        src.execute("COMMIT")
    event_rows = []
    for (
        event_id,
        created_at,
        tool_use_id,
        session_id,
        agent_id,
        id_advertised,
        header_digest,
        arm,
        holdout_rate,
        injected_chars,
        memory_ids,
    ) in events:
        try:
            ids = json.loads(memory_ids)
        except (TypeError, ValueError):
            ids = []
        memory_keys = [keyed_hash(m, key) for m in ids if isinstance(m, str)]
        event_rows.append(
            (
                keyed_hash(event_id, key),
                created_at,
                stream_key(session_id, agent_id, key) if isinstance(session_id, str) else None,
                _opt_key(tool_use_id, key),
                id_advertised,
                header_digest,
                arm,
                holdout_rate,
                injected_chars,
                json.dumps(memory_keys),
            )
        )
    memory_rows = [
        (keyed_hash(sid, key), keyed_hash(mid, key), eligible, lexical, dirs, base, grams)
        for sid, mid, eligible, lexical, dirs, base, grams in memories
    ]
    opportunity_rows = [
        (
            keyed_hash(oid, key),
            _opt_key(sid, key),
            arm,
            rate,
            decision if isinstance(decision, str) and _LABEL_RE.match(decision) else "other",
            created_at,
        )
        for oid, sid, arm, rate, decision, created_at in opportunities
    ]
    db.execute("BEGIN IMMEDIATE")
    try:
        before = db.total_changes
        db.executemany(
            "INSERT OR IGNORE INTO assignments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", event_rows
        )
        added = db.total_changes - before
        db.executemany(
            "INSERT OR IGNORE INTO assignment_memories VALUES (?, ?, ?, ?, ?, ?, ?)", memory_rows
        )
        db.executemany(
            "INSERT OR IGNORE INTO assignment_opportunities VALUES (?, ?, ?, ?, ?, ?)",
            opportunity_rows,
        )
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return added


# ── modes ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ExtractSummary:
    run_id: int
    files_read: int
    files_unchanged: int
    files_halted: int
    files_skipped: int
    assignments_added: int
    key_fingerprint: str


def extract(
    trial_db: Path,
    feedback_db: Path,
    projects_dir: Path,
    *,
    claude_settings: Path = DEFAULT_CLAUDE_SETTINGS,
    stats_retention_days: int | None = None,
    casefold: bool = _PLATFORM_CASEFOLD,
    now: Callable[[], float] = time.time,
) -> ExtractSummary:
    """One daily run: pin/check the key, extract new transcript lines, copy assignments."""
    key = load_hmac_key(feedback_db)
    if not projects_dir.expanduser().is_dir():
        raise TrialError(f"transcript directory not found: {projects_dir}")
    with closing(open_trial_db(trial_db)) as db:
        fingerprint = pin_key(db, key)
        started = now()
        last = db.execute("SELECT MAX(ended_at) FROM coverage").fetchone()[0]
        if last is not None and started - last > STALE_RUN_SECONDS:
            _warn(
                f"last extractor run was {(started - last) / 86400:.1f} days ago; "
                "transcripts older than cleanupPeriodDays may be gone"
            )
        retention = (
            stats_retention_days if stats_retention_days is not None else _stats_retention_days()
        )
        cursor = db.execute(
            "INSERT INTO coverage (started_at, cleanup_period_days, stats_retention_days, "
            "key_fingerprint) VALUES (?, ?, ?, ?)",
            (started, _cleanup_period_days(claude_settings), retention, fingerprint),
        )
        run_id = int(cursor.lastrowid or 0)
        transcripts, skipped = discover(projects_dir.expanduser())
        counts = {"read": 0, "unchanged": 0, "halted": 0}
        for transcript in transcripts:
            counts[_extract_file(db, transcript, run_id, key, casefold)] += 1
        added = copy_assignments(db, feedback_db, key)
        db.execute(
            "UPDATE coverage SET ended_at = ?, files_read = ?, files_skipped = ?, "
            "files_halted = ? WHERE run_id = ?",
            (now(), counts["read"], skipped, counts["halted"], run_id),
        )
    _restrict_mode(trial_db.expanduser())
    return ExtractSummary(
        run_id,
        counts["read"],
        counts["unchanged"],
        counts["halted"],
        skipped,
        added,
        fingerprint,
    )


def burn_in_stoplist(rows: Iterable[tuple[str, str]]) -> set[str]:
    """Grams in the snippets of more than two distinct memories.

    *rows* are ``(memory_id, snippet_grams JSON)``. A memory's grams are the
    union over all its rows (its preview can differ between renders), so a
    memory surfaced many times still counts once.
    """
    per_memory: dict[str, set[str]] = {}
    for memory_id, grams_json in rows:
        try:
            grams = json.loads(grams_json)
        except (TypeError, ValueError):
            continue
        if isinstance(grams, list):
            per_memory.setdefault(memory_id, set()).update(g for g in grams if isinstance(g, str))
    counts: dict[str, int] = {}
    for grams in per_memory.values():
        for gram in grams:
            counts[gram] = counts.get(gram, 0) + 1
    return {gram for gram, count in counts.items() if count > 2}


def freeze(
    trial_db: Path,
    feedback_db: Path,
    *,
    holdout_rate: float,
    target: int,
    min_days: float = BURN_IN_MIN_DAYS,
    min_events: int = BURN_IN_MIN_EVENTS,
    now: Callable[[], float] = time.time,
) -> dict[str, object]:
    """End the burn-in: write the one-row trial record with the frozen stoplist."""
    if not 0 < holdout_rate <= 0.5:
        raise TrialError("--holdout-rate must be in (0, 0.5], the range collection clamps to")
    if target <= 0:
        raise TrialError("--target must be positive")
    key = load_hmac_key(feedback_db)
    if not trial_db.expanduser().exists():
        raise TrialError("no extractor run yet; the burn-in starts at the first run")
    with closing(open_trial_db(trial_db)) as db:
        start = db.execute("SELECT MIN(started_at) FROM coverage").fetchone()[0]
        if start is None:
            raise TrialError("no extractor run yet; the burn-in starts at the first run")
        fingerprint = pin_key(db, key)
        if db.execute("SELECT 1 FROM trial_record").fetchone() is not None:
            raise TrialError("the trial record is already frozen")
        if db.execute("SELECT 1 FROM streams LIMIT 1").fetchone() is None:
            raise TrialError("no transcript has been extracted yet; check --projects-dir")
        # the shortest retention any run recorded: a setting raised later cannot
        # bring back rows an earlier, shorter one already deleted
        shortest = db.execute(
            "SELECT MIN(stats_retention_days) FROM coverage WHERE stats_retention_days > 0"
        ).fetchone()[0]
        frozen_at = now()
        elapsed_days = (frozen_at - start) / 86400
        if elapsed_days < min_days:
            raise TrialError(f"burn-in has run {elapsed_days:.1f} days; needs {min_days}")
        if shortest is not None and elapsed_days > shortest:
            raise TrialError(
                f"burn-in ({elapsed_days:.1f} days) is longer than stats_retention_days "
                f"({shortest}); its earliest snippets may be gone"
            )
        resolved = feedback_db.expanduser().resolve()
        with closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)) as src:
            # one read snapshot for the arm check and the burn-in reads, so a draw
            # committed between them cannot slip into the frozen stoplist unseen
            src.execute("BEGIN")
            src.execute("SELECT 1 FROM sqlite_master LIMIT 1")  # starts the snapshot
            drawn = False
            for table in ("surfacing_events", "surfacing_opportunities"):
                columns = {str(r[1]) for r in src.execute(f"PRAGMA table_info('{table}')")}
                if (
                    "arm" in columns
                    and src.execute(
                        f"SELECT 1 FROM {table} WHERE arm IS NOT NULL LIMIT 1"
                    ).fetchone()
                ):
                    drawn = True
            if drawn:
                src.execute("COMMIT")
                raise TrialError(
                    "drawn events already exist; holdout_rate must stay 0 until after the freeze"
                )
            # the population a draw can reach: hook calls carrying both host ids
            # (proxy events and events from before the ids existed never are)
            events_columns = {
                str(r[1]) for r in src.execute("PRAGMA table_info('surfacing_events')")
            }
            if not {"tool_use_id", "host_session_id"} <= events_columns:
                src.execute("COMMIT")
                raise TrialError("stm_feedback.db predates hook provenance; upgrade STM first")
            window = (
                "e.created_at >= ? AND e.created_at < ? "
                "AND e.tool_use_id IS NOT NULL AND e.host_session_id IS NOT NULL"
            )
            events = src.execute(
                f"SELECT COUNT(*) FROM surfacing_events e WHERE {window}", (start, frozen_at)
            ).fetchone()[0]
            rows = src.execute(
                "SELECT p.memory_id, p.snippet_grams FROM surfacing_memory_paths p "
                f"JOIN surfacing_events e ON e.id = p.surfacing_id WHERE {window}",
                (start, frozen_at),
            ).fetchall()
            src.execute("COMMIT")
        if events < min_events:
            raise TrialError(f"burn-in has {events} events; needs {min_events}")
        stoplist = pack_grams(burn_in_stoplist(rows))
        digest = hashlib.sha256(stoplist).hexdigest()
        db.execute(
            "INSERT INTO trial_record VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stoplist,
                digest,
                len(stoplist) // 16,
                start,
                frozen_at,
                events,
                WINDOW_ENTRIES,
                WINDOW_SECONDS,
                holdout_rate,
                target,
                fingerprint,
                frozen_at,
            ),
        )
    _restrict_mode(trial_db.expanduser())
    return {
        "stoplist_size": len(stoplist) // 16,
        "stoplist_sha256": digest,
        "burnin_events": events,
        "burnin_days": round(elapsed_days, 2),
        "key_fingerprint": fingerprint,
    }


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def _day(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).date().isoformat()


def _days(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds / 86400, 2)


def status(
    trial_db: Path, feedback_db: Path, *, now: Callable[[], float] = time.time
) -> dict[str, object]:
    """Progress toward the frozen target, read without touching any outcome.

    The count is the protocol's stopping unit — an eligible memory row of a copied
    assignment, dated at or after ``frozen_at``, drawn at the record's rate — but
    it is **provisional**: no retention-gap exclusion is applied, and none is
    judged. Whether a gap lost assignments depends on the retention the daemon
    actually pruned with, which the settings each extractor run recorded cannot
    prove, so the coverage facts are reported raw and the stopping decision is
    left to the analysis. Nothing here is per arm and no outcome table is read,
    so a status reading is never an interim look.
    """
    try:
        key = load_hmac_key(feedback_db)
        path = trial_db.expanduser()
        present = path.exists()
        # absolute(), not resolve(): a symlink loop then fails in SQLite (a refusal
        # naming only the error type) instead of raising with the path in hand
        uri = f"{path.absolute().as_uri()}?mode=ro"
    except OSError as exc:  # e.g. a parent directory that cannot be searched
        raise TrialError(f"cannot inspect the database paths ({type(exc).__name__})") from exc
    if not present:
        raise TrialError("no trial database yet; the extractor has not run")
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            # one read snapshot, so a run committing between two counts cannot
            # make them disagree
            db.execute("BEGIN")
            record = db.execute(
                "SELECT frozen_at, holdout_rate, target_count, key_fingerprint FROM trial_record"
            ).fetchone()
            if record is None:
                raise TrialError(
                    "the trial record is not frozen yet; run --freeze after the burn-in"
                )
            frozen_at, rate, target, fingerprint = record
            if fingerprint != key_fingerprint(key):
                raise TrialError(
                    "the HMAC key differs from the one the trial record was frozen under"
                )

            def count(sql: str, args: tuple[object, ...] = ()) -> int:
                return int(db.execute(sql, args).fetchone()[0])

            eligible = (
                "SELECT COUNT(*) FROM assignment_memories m "
                "JOIN assignments a ON a.event_key = m.event_key WHERE m.eligible = 1"
            )
            assigned = count("SELECT COUNT(*) FROM assignments")
            pre_freeze = count(
                "SELECT COUNT(*) FROM assignments WHERE created_at < ?", (frozen_at,)
            )
            eligible_rows = count(eligible)
            rate_excluded = count(eligible + " AND a.holdout_rate IS NOT ?", (rate,))
            candidates = count(
                eligible + " AND a.created_at >= ? AND a.holdout_rate IS ?", (frozen_at, rate)
            )
            first, last = db.execute(
                "SELECT MIN(created_at), MAX(created_at) FROM assignments"
            ).fetchone()
            runs = db.execute(
                "SELECT started_at, ended_at, stats_retention_days, cleanup_period_days "
                "FROM coverage ORDER BY started_at, run_id"
            ).fetchall()
            db.execute("COMMIT")
    except sqlite3.Error as exc:
        raise TrialError(f"cannot read the trial database ({type(exc).__name__})") from exc

    at = now()
    completed = [r for r in runs if r[1] is not None]
    unfinished = [r[0] for r in runs if r[1] is None]
    # Gaps are measured against the latest end reached so far, so a long run that
    # an earlier-starting one still covers is not a gap. A gap wholly before the
    # freeze holds no assignment and is skipped.
    gaps: list[float] = []
    spans: list[float] = []
    overlap = False
    reach: float | None = None
    for prev, nxt in zip(completed, completed[1:]):
        reach = prev[1] if reach is None else max(reach, prev[1])
        if nxt[1] < frozen_at:
            continue
        overlap = overlap or nxt[0] < reach
        gaps.append(max(0.0, nxt[0] - reach))
        spans.append(nxt[1] - prev[0])
    observed = max(gaps, default=None)
    # The worst case (one copy anywhere inside each run) is the next run's end
    # minus this run's start only while runs are disjoint; once they overlap the
    # copies can fall in any order, so no bound is claimed.
    worst = None if overlap else max(spans, default=None)
    since_freeze = [r for r in completed if r[1] >= frozen_at]
    last_completed = max((r[1] for r in completed), default=None)
    since_copy = None if not completed else at - completed[-1][0]
    cleanups = [r[3] for r in since_freeze if r[3] and r[3] > 0]
    notes: list[str] = []
    if overlap:
        notes.append("finished extractor runs overlap since the freeze; no worst-case gap is given")
    widest = max((g for g in (worst, observed, since_copy) if g is not None), default=None)
    if cleanups and widest is not None and widest > min(cleanups) * 86400:
        notes.append(
            f"a gap since the freeze (up to {widest / 86400:.1f} days) is longer than the "
            f"shortest recorded cleanupPeriodDays ({min(cleanups)}); outcomes from that span "
            "may be missing"
        )
    if pre_freeze:
        notes.append(f"{pre_freeze} assignment(s) predate frozen_at; the analysis will refuse")
    if unfinished:
        notes.append(f"{len(unfinished)} coverage run(s) never finished (running or crashed)")
    if last_completed is None:
        notes.append("no extractor run has finished")
    elif at - last_completed > STALE_RUN_SECONDS:
        notes.append(
            f"the last finished extractor run was {(at - last_completed) / 86400:.1f} days ago"
        )
    return {
        "frozen_at": _iso(frozen_at),
        "holdout_rate": rate,
        "target_count": target,
        "assigned_events": assigned,
        "pre_freeze_events": pre_freeze,
        "eligible_rows": eligible_rows,
        "rate_excluded_rows": rate_excluded,
        "analysable_candidates": candidates,
        "progress": round(candidates / target, 4) if target else None,
        "first_assignment_day": _day(first),
        "last_assignment_day": _day(last),
        "coverage": {
            "completed_runs": len(completed),
            "unfinished_runs": len(unfinished),
            "newest_unfinished_start": _iso(max(unfinished, default=None)),
            "last_completed_run": _iso(last_completed),
            "days_since_last_completed_run": _days(
                None if last_completed is None else at - last_completed
            ),
            # the copy happens somewhere inside a run, so the time since the last
            # copy is at most now minus that run's start
            "worst_case_days_since_last_copy": _days(since_copy),
            "max_observed_gap_days_since_freeze": _days(observed),
            "max_worst_case_gap_days_since_freeze": _days(worst),
            "recorded_stats_retention_days": sorted({r[2] for r in since_freeze}),
            "recorded_cleanup_period_days": sorted({r[3] for r in since_freeze}),
        },
        "notes": notes,
    }


def _hex_set(blob: bytes | None) -> frozenset[str]:
    return frozenset(unpack_grams(blob)) if blob else frozenset()


def _json_set(text: str | None) -> frozenset[str]:
    return frozenset(json.loads(text)) if text else frozenset()


def load_resolve_inputs(
    db: sqlite3.Connection,
) -> tuple[list[Assignment], list[MemoryRow], Ledger, frozenset[str]]:
    """Decode the trial DB into :func:`memtomem_stm.surfacing.trial.resolve`'s inputs.

    Hash sets are stored two ways — BLOBs of packed digests for what the
    extractor took from transcripts, JSON lists for what it copied from
    ``stm_feedback.db`` — and both come back as sets of hex keys. The stoplist is
    empty until ``--freeze`` wrote the trial record.
    """
    assignments = [
        Assignment(
            event_key=row[0],
            created_at=row[1],
            stream_key=row[2],
            call_key=row[3],
            id_advertised=bool(row[4]),
            header_digest=row[5],
            arm=row[6],
            holdout_rate=row[7],
        )
        for row in db.execute(
            "SELECT event_key, created_at, stream_key, call_key, id_advertised,"
            " header_digest, arm, holdout_rate FROM assignments"
        )
    ]
    memory_rows = [
        MemoryRow(
            event_key=row[0],
            memory_key=row[1],
            eligible=bool(row[2]),
            path_hash_lexical=row[3],
            dir_hashes=_json_set(row[4]),
            basename_hash=row[5],
            snippet_grams=_json_set(row[6]),
        )
        for row in db.execute(
            "SELECT event_key, memory_key, eligible, path_hash_lexical, dir_hashes,"
            " basename_hash, snippet_grams FROM assignment_memories"
        )
    ]
    entries = tuple(
        LedgerEntry(
            stream_key=row[0],
            ordinal=row[1],
            call_key=row[2],
            message_key=row[3],
            eligible=bool(row[4]),
            ok=None if row[5] is None else bool(row[5]),
            ts=row[6],
            paths=_hex_set(row[7]),
            patterns=_hex_set(row[8]),
        )
        for row in db.execute(
            "SELECT l.stream_key, l.ordinal, l.call_key, l.message_key, l.eligible, l.ok, l.ts,"
            " p.paths, p.patterns FROM ledger l LEFT JOIN entry_paths p"
            " ON p.stream_key = l.stream_key AND p.call_key = l.call_key"
            " AND p.ordinal = l.ordinal"
        )
    )
    outputs = tuple(
        OutputRecord(stream_key=row[0], ordinal=row[1], ts=row[2], grams=_hex_set(row[3]))
        for row in db.execute("SELECT stream_key, ordinal, ts, grams FROM output_grams")
    )
    injections = tuple(
        InjectionRecord(
            stream_key=row[0],
            ordinal=row[1],
            call_key=row[2],
            ts=row[3],
            event_key=row[4],
            header_sha256=row[5],
            stm_wrapped=bool(row[6]),
            grams=_hex_set(row[7]),
        )
        for row in db.execute(
            "SELECT stream_key, ordinal, call_key, ts, event_key, header_sha256, stm_wrapped,"
            " grams FROM injection_grams"
        )
    )
    streams = frozenset(row[0] for row in db.execute("SELECT stream_key FROM streams"))
    record = db.execute("SELECT stoplist FROM trial_record WHERE id = 1").fetchone()
    stoplist = _hex_set(record[0]) if record else frozenset()
    return assignments, memory_rows, Ledger(streams, entries, outputs, injections), stoplist


# --- analysis (--preflight, --analyze, --replay) --------------------------------

PREFLIGHT_FAILED_EXIT = 2

_PREFLIGHT_READS = frozenset(
    {("meta", "name"), ("meta", "value")}
    | {
        ("trial_record", c)
        for c in (
            "stoplist",
            "stoplist_sha256",
            "stoplist_size",
            "burnin_start",
            "n",
            "t",
            "holdout_rate",
            "target_count",
            "key_fingerprint",
            "frozen_at",
        )
    }
    | {
        ("coverage", c)
        for c in ("run_id", "started_at", "ended_at", "stats_retention_days", "cleanup_period_days")
    }
    | {("assignments", c) for c in ("event_key", "created_at", "holdout_rate")}
    | {("assignment_memories", c) for c in ("event_key", "eligible")}
)
"""Every (table, column) the preflight may read. Enforced on the connection, so a
read of an arm or an outcome — directly or through a view — fails instead."""


def _preflight_guard(action: int, table: str | None, column: str | None, *_: object) -> int:
    if action == sqlite3.SQLITE_READ and (table or "", column or "") not in _PREFLIGHT_READS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _load_key_quietly(feedback_db: Path) -> bytes:
    """The HMAC key, with failures reported without the path or the key."""
    try:
        return load_hmac_key(feedback_db)
    except Exception as exc:  # the loader names the resolved path; never echo it
        raise TrialError(f"cannot read the HMAC key ({type(exc).__name__})") from None


@dataclass(frozen=True)
class _Record:
    stoplist: bytes
    stoplist_sha256: str
    stoplist_size: int
    burnin_start: float
    n: int
    t: int
    holdout_rate: float
    target_count: int
    key_fingerprint: str
    frozen_at: float


def _finite(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)  # type: ignore[arg-type]


def _run_well_formed(run: tuple[Any, ...]) -> bool:
    """A coverage row as ``extract()`` writes it: a finished run ends at or after it starts."""
    _, started, ended, retention, cleanup = run
    return (
        _finite(started)
        and type(retention) is int
        and type(cleanup) is int
        and (ended is None or (_finite(ended) and ended >= started))
    )


def _record_in_range(record: _Record) -> bool:
    """The ranges and storage types ``freeze()`` writes; SQLite would store anything."""

    return (
        all(type(v) is int and v > 0 for v in (record.target_count, record.n, record.t))
        and _finite(record.holdout_rate)
        and 0 < record.holdout_rate <= 0.5
        and _finite(record.frozen_at)
        and _finite(record.burnin_start)
        and type(record.stoplist) is bytes
        and type(record.stoplist_size) is int
        and type(record.stoplist_sha256) is str
    )


def _preflight(db: sqlite3.Connection, key: bytes) -> tuple[dict[str, Any], _Record | None]:
    """Every check the analysis needs before it may read an outcome or an arm.

    Reads only ``meta``, ``trial_record``, ``coverage``, the event key, date and
    rate of ``assignments`` and the event key and eligibility of
    ``assignment_memories`` — never an arm, an opportunity or a transcript table.
    """
    checks: dict[str, Any] = {}
    row = db.execute(
        "SELECT stoplist, stoplist_sha256, stoplist_size, burnin_start, n, t, holdout_rate,"
        " target_count, key_fingerprint, frozen_at FROM trial_record"
    ).fetchone()
    if row is None:
        checks["trial_record"] = {"ok": False}
        for name in (
            "key",
            "stoplist",
            "coverage",
            "writer",
            "eligibility",
            "pre_freeze",
            "retention_gap",
            "target",
        ):
            checks[name] = {"ok": None}
        checks["follow_up"] = {"ok": None}
        return {"ok": False, "checks": checks}, None
    record = _Record(*row)
    # the ranges freeze() enforces; a record outside them cannot gate anything
    checks["trial_record"] = {"ok": _record_in_range(record)}
    if not checks["trial_record"]["ok"]:
        for name in (
            "key",
            "stoplist",
            "coverage",
            "writer",
            "eligibility",
            "pre_freeze",
            "retention_gap",
        ):
            checks[name] = {"ok": None}
        checks["target"] = {"ok": None}
        checks["follow_up"] = {"ok": None}
        return {"ok": False, "checks": checks}, None
    pin = db.execute("SELECT value FROM meta WHERE name = 'key_fingerprint'").fetchone()
    live = key_fingerprint(key)
    checks["key"] = {
        "ok": pin is not None and pin[0] == live == record.key_fingerprint,
        "pinned": pin is not None,
    }
    blob = record.stoplist or b""
    checks["stoplist"] = {
        "ok": hashlib.sha256(blob).hexdigest() == record.stoplist_sha256
        and len(blob) == 16 * record.stoplist_size,
    }

    runs = db.execute(
        "SELECT run_id, started_at, ended_at, stats_retention_days, cleanup_period_days"
        " FROM coverage ORDER BY started_at, run_id"
    ).fetchall()
    malformed_runs = sum(1 for r in runs if not _run_well_formed(r))
    checks["coverage"] = {"ok": malformed_runs == 0, "malformed_runs": malformed_runs}
    if malformed_runs:
        for name in ("writer", "eligibility", "pre_freeze", "retention_gap", "target", "follow_up"):
            checks[name] = {"ok": None}
        return {"ok": False, "checks": checks}, None
    latest = runs[-1] if runs else None
    unfinished = sum(1 for r in runs if r[2] is None)
    checks["writer"] = {
        "ok": latest is not None and latest[2] is not None,
        "older_unfinished_runs": unfinished
        - (1 if latest is not None and latest[2] is None else 0),
    }

    events = {
        r[0]: (r[1], r[2])
        for r in db.execute("SELECT event_key, created_at, holdout_rate FROM assignments")
    }
    eligible: dict[str, int] = {}
    malformed = orphans = 0
    for event_key, flag in db.execute("SELECT event_key, eligible FROM assignment_memories"):
        if event_key not in events:
            orphans += 1
        if flag == 1:
            eligible[event_key] = eligible.get(event_key, 0) + 1
        elif flag != 0:
            malformed += 1
    checks["eligibility"] = {
        "ok": malformed == 0 and orphans == 0,
        "non_binary_rows": malformed,
        # the extractor copies a memory row only with its event; one without is damage
        "rows_without_assignment": orphans,
    }
    pre_freeze = sum(1 for created, _ in events.values() if created < record.frozen_at)
    checks["pre_freeze"] = {"ok": pre_freeze == 0, "events": pre_freeze}

    # every run, not those after the recorded burn-in start: freeze() records the
    # earliest run's start there, so the two agree unless the record is damaged
    gap = coverage_gaps(((r[0], r[1], r[2], r[3]) for r in runs), float("-inf"))
    before_freeze = any(r[2] is not None and r[2] < record.frozen_at for r in runs)
    checks["retention_gap"] = {
        "ok": before_freeze and gap.breaches == 0,
        "completed_run_before_freeze": before_freeze,
        "max_gap_seconds": gap.max_gap_seconds,
        "threshold_seconds": gap.threshold_seconds,
        "excluded_intervals": 0 if before_freeze and gap.breaches == 0 else None,
    }

    def analysable(event_key: str) -> bool:
        created, rate = events[event_key]
        return created >= record.frozen_at and rate is not None and rate == record.holdout_rate

    rows = sum(count for key_, count in eligible.items() if key_ in events and analysable(key_))
    checks["target"] = {
        "ok": rows >= record.target_count,
        "analysable_rows": rows,
        "target_count": record.target_count,
    }
    last_start = max((r[1] for r in runs if r[2] is not None), default=None)
    last_assignment = max((created for created, _ in events.values()), default=None)
    checks["follow_up"] = {
        "ok": last_start is not None
        and (last_assignment is None or last_start >= last_assignment + record.t),
        "t": record.t,
    }
    ok = all(c["ok"] is True for c in checks.values())
    return {"ok": ok, "checks": checks}, record


def _open_ro(trial_db: Path) -> sqlite3.Connection:
    try:
        path = trial_db.expanduser()
        present = path.exists()
        uri = f"{path.absolute().as_uri()}?mode=ro"
    except OSError as exc:
        raise TrialError(f"cannot inspect the database paths ({type(exc).__name__})") from None
    if not present:
        raise TrialError("no trial database yet; the extractor has not run")
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise TrialError(f"cannot open the trial database ({type(exc).__name__})") from None


# The trial database is trusted to hold what the extractor wrote; the checks
# validate what the analysis gates on, not every stored value. A value edited by
# hand can still fail somewhere past them, with any exception class, so both
# modes turn every failure into one refusal that carries only the class. Past the
# preflight, outcomes are in memory: a traceback must print neither them nor the
# pseudonymous identifier a lookup error carries.
def _refusal(exc: Exception) -> TrialError:
    if isinstance(exc, TrialError):
        return exc
    if isinstance(exc, sqlite3.Error):
        return TrialError(f"cannot read the trial database ({type(exc).__name__})")
    return TrialError(f"the trial database is inconsistent ({type(exc).__name__})")


def preflight(trial_db: Path, feedback_db: Path) -> dict[str, Any]:
    """Run the analysis checks alone; reads no outcome and no arm."""
    key = _load_key_quietly(feedback_db)
    try:
        with closing(_open_ro(trial_db)) as db:
            db.set_authorizer(_preflight_guard)
            db.execute("BEGIN")
            result, _ = _preflight(db, key)
            db.execute("COMMIT")
    except Exception as exc:
        raise _refusal(exc) from None
    return result


def _arm_counts(items: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = {arm: 0 for arm in ARMS}
    for arm in items:
        counts[arm] += 1
    return counts


def _report(
    record: _Record,
    checks: dict[str, Any],
    assignments: list[Assignment],
    memory_rows: list[MemoryRow],
    ledger: Ledger,
    stoplist: frozenset[str],
    kinds: dict[str, bool],
    halted: frozenset[str],
    opportunities: list[tuple[str | None, str]],
    runs: list[tuple[int, float, float | None, int, int]],
) -> tuple[dict[str, Any], tuple[StreamCounts, ...]]:
    seed = int(record.stoplist_sha256[:16], 16)
    outcomes = resolve(assignments, memory_rows, ledger, stoplist, n=record.n, t=record.t)
    facts = event_facts(assignments, ledger)
    by_event = {a.event_key: a for a in assignments}

    def in_population(a: Assignment) -> bool:
        return a.created_at >= record.frozen_at and a.holdout_rate == record.holdout_rate

    def cluster(a: Assignment) -> str:
        return f"stream:{a.stream_key}" if a.stream_key is not None else f"event:{a.event_key}"

    def stratum(a: Assignment) -> str:
        kind = kinds.get(a.stream_key) if a.stream_key is not None else None
        return "unknown" if kind is None else ("subagent" if kind else "main")

    rows = [o for o in outcomes if in_population(by_event[o.event_key])]
    indices = stream_indices(cluster(by_event[o.event_key]) for o in rows)
    counts = aggregate(((cluster(by_event[o.event_key]), o.arm, o.y1, o.y2) for o in rows), indices)
    kind_of_index = {
        indices[cluster(by_event[o.event_key])]: stratum(by_event[o.event_key]) for o in rows
    }

    eligible_events = {m.event_key for m in memory_rows if m.eligible}
    rate_off = [a for a in assignments if not in_population(a)]
    rate_off_rows = [
        m for m in memory_rows if m.eligible and not in_population(by_event[m.event_key])
    ]
    population_period = [a for a in assignments if in_population(a)]
    row_events = {o.event_key for o in rows}
    population_events = [a for a in population_period if a.event_key in row_events]

    strata: dict[str, Any] = {}
    for name in ("main", "subagent", "unknown"):
        subset = [c for c in counts if kind_of_index[c.stream_index] == name]
        strata[name] = descriptive(subset)
        strata[name]["events"] = _arm_counts(
            by_event[k].arm for k in row_events if stratum(by_event[k]) == name
        )

    def event_block(events: list[EventFacts]) -> dict[str, Any]:
        shown = [f for f in events if f.arm == "shown"]
        return {
            "events": _arm_counts(f.arm for f in events),
            "arm_violation": _arm_counts(f.arm for f in events if f.arm_violation),
            "stream_mismatch": _arm_counts(f.arm for f in events if f.stream_mismatch),
            "shown_undelivered": {
                b: sum(1 for f in shown if f.delivery == "undelivered" and f.delivery_basis == b)
                for b in ("id", "header")
            },
            "shown_ambiguous_delivery": {
                b: sum(
                    1 for f in shown if f.delivery == "ambiguous_delivery" and f.delivery_basis == b
                )
                for b in ("id", "header")
            },
        }

    population_keys = {a.event_key for a in population_events}
    groups: dict[tuple[str, str], list[Assignment]] = {}
    for a in assignments:
        if a.stream_key is not None and a.call_key is not None:
            groups.setdefault((a.stream_key, a.call_key), []).append(a)
    dup = [g for g in groups.values() if len(g) > 1]

    first_row: dict[str, Outcome] = {}
    for o in rows:
        first_row.setdefault(o.event_key, o)
    windows = [o for o in first_row.values() if o.status == "ok"]

    def window_count(pred: Callable[[Outcome], bool]) -> dict[str, int]:
        return _arm_counts(o.arm for o in windows if pred(o))

    def in_halted(o: Outcome) -> bool:
        return by_event[o.event_key].stream_key in halted

    known = set(by_event)
    transcript_gap = coverage_gaps(((r[0], r[1], r[2], r[4]) for r in runs), float("-inf"))
    report: dict[str, Any] = {
        "schema": 1,
        "python": platform.python_version(),
        "seed": seed,
        "bootstrap_reps": BOOTSTRAP_REPS,
        "stream_order": "sorted by the SHA-256 of each stream identifier; independent of arm and outcome",
        "trial": {
            "frozen_at": _iso(record.frozen_at),
            "burnin_start": _iso(record.burnin_start),
            "holdout_rate": record.holdout_rate,
            "target_count": record.target_count,
            "n": record.n,
            "t": record.t,
            "stoplist_size": record.stoplist_size,
        },
        "preflight": checks,
        "population": {
            "events": _arm_counts(a.arm for a in population_events),
            "events_without_eligible_memory": _arm_counts(
                a.arm for a in population_period if a.event_key not in eligible_events
            ),
            "rate_excluded_events": _arm_counts(a.arm for a in rate_off),
            "rate_excluded_rows": _arm_counts(by_event[m.event_key].arm for m in rate_off_rows),
            "retention_gap_excluded_rows": 0,
        },
        "derived": derived(counts, seed),
        "strata": strata,
        "integrity": {
            "all_assigned_events": event_block(list(facts)),
            "population_events": event_block([f for f in facts if f.event_key in population_keys]),
            "duplicate_runs": {
                "groups": len(dup),
                "events": _arm_counts(a.arm for g in dup for a in g),
                "mixed_arm_groups": sum(1 for g in dup if len({a.arm for a in g}) > 1),
                "groups_with_excluded_member": sum(
                    1 for g in dup if any(not in_population(a) for a in g)
                ),
                "groups_with_member_without_eligible_memory": sum(
                    1 for g in dup if any(a.event_key not in eligible_events for a in g)
                ),
            },
            "windows": {
                "observed": _arm_counts(o.arm for o in windows),
                "short": window_count(lambda o: o.window_len < record.n),
                "stale_entry": window_count(lambda o: o.stale_entry),
                "clock_anomaly": window_count(lambda o: o.clock_anomaly),
                "null_ts": window_count(lambda o: o.null_ts),
                "shared_ordinal": window_count(lambda o: o.shared_ordinal),
            },
            "memory_rows": {
                "missing": {
                    s: _arm_counts(o.arm for o in rows if o.status == s)
                    for s in ("not_extracted", "no_ledger", "no_timestamp")
                },
                "reexposed": {
                    str(v).lower(): _arm_counts(o.arm for o in rows if o.reexposed is v)
                    for v in (True, False)
                },
                "crossover_withheld": sum(
                    1 for o in rows if o.arm == "withheld" and o.reexposed is True
                ),
            },
            "unrecorded_draws_lower_bound": _arm_counts(
                arm
                for event_key, arm in opportunities
                if event_key is None or event_key not in known
            ),
            "holdout_unrecorded": "unreadable: held only in the daemon's memory",
            # A rewritten transcript halts its stream: nothing after the rewrite is
            # copied, so a window there can be cut short and still resolve as
            # observed. Reported only; whether such rows count as missing is not a
            # rule the pre-registration sets.
            "halted_streams": {
                "streams": len(halted),
                "rows": _arm_counts(o.arm for o in rows if in_halted(o)),
                "observed_rows": _arm_counts(
                    o.arm for o in rows if in_halted(o) and o.status == "ok"
                ),
            },
            "coverage": {
                "completed_runs": sum(1 for r in runs if r[2] is not None),
                "retention_gap": checks["retention_gap"],
                "transcript_gap": {
                    "max_gap_seconds": transcript_gap.max_gap_seconds,
                    "threshold_seconds": transcript_gap.threshold_seconds,
                    "breaches": transcript_gap.breaches,
                },
            },
        },
    }
    return report, counts


def analyze(trial_db: Path, feedback_db: Path) -> dict[str, Any]:
    """Preflight, then — only if it passes — resolve every outcome and estimate.

    Returns one document, ``{"report": ..., "export": ...}``, for the caller to
    print. Nothing is written: where the document goes is the operator's choice.
    """
    key = _load_key_quietly(feedback_db)
    try:
        with closing(_open_ro(trial_db)) as db:
            db.set_authorizer(_preflight_guard)
            db.execute("BEGIN")
            result, record = _preflight(db, key)
            if not result["ok"] or record is None:
                failed = sorted(n for n, c in result["checks"].items() if c["ok"] is not True)
                raise TrialError("preflight failed: " + ", ".join(failed))
            db.set_authorizer(None)
            assignments, memory_rows, ledger, stoplist = load_resolve_inputs(db)
            kinds: dict[str, bool] = {}
            halted_keys: set[str] = set()
            for skey, is_subagent, halted_flag in db.execute(
                "SELECT stream_key, is_subagent, halted FROM streams"
            ):
                kinds[skey] = bool(is_subagent)
                if halted_flag:
                    halted_keys.add(skey)
            opportunities = [
                (r[0], r[1])
                for r in db.execute("SELECT event_key, arm FROM assignment_opportunities")
            ]
            runs = db.execute(
                "SELECT run_id, started_at, ended_at, stats_retention_days, cleanup_period_days"
                " FROM coverage ORDER BY started_at, run_id"
            ).fetchall()
            db.execute("COMMIT")
    except Exception as exc:
        raise _refusal(exc) from None
    try:
        report, counts = _report(
            record,
            result["checks"],
            assignments,
            memory_rows,
            ledger,
            stoplist,
            kinds,
            frozenset(halted_keys),
            opportunities,
            runs,
        )
    except Exception as exc:
        raise _refusal(exc) from None
    return {"report": report, "export": export_document(counts)}


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def replay(analysis_path: Path) -> dict[str, Any]:
    """Recompute the report's ``derived`` block from the export and the report's seed.

    Every number the export determines lives in that one block, so the whole
    block must come back identical, compared as decoded JSON re-serialized: an
    integer and a float differ, and two decimal spellings of one binary64
    float are the same value. This proves the export carries the result
    before the trial database is deleted; it does not vouch for the report's
    other sections, which the export cannot reconstruct (strata need stream
    kinds, integrity counts need the transcripts). Their agreement with the
    block is a property of :func:`_report`, pinned by its tests.
    """
    try:
        doc = json.loads(
            analysis_path.expanduser().read_text(encoding="utf-8"), object_pairs_hook=_no_duplicates
        )
    except (OSError, ValueError) as exc:
        raise TrialError(f"cannot read the analysis ({type(exc).__name__})") from None
    if not isinstance(doc, dict) or set(doc) != {"report", "export"}:
        raise TrialError("the analysis must hold exactly 'report' and 'export'")
    report = doc["report"]
    if not isinstance(report, dict) or type(report.get("schema")) is not int:
        raise TrialError("the report is not an analysis report")
    if report["schema"] != 1 or "derived" not in report:
        raise TrialError("the report is not an analysis report")
    seed, reps = report.get("seed"), report.get("bootstrap_reps")
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise TrialError("the report's seed is not an unsigned 64-bit integer")
    if type(reps) is not int or reps != BOOTSTRAP_REPS:
        raise TrialError(f"the report's replicate count is not {BOOTSTRAP_REPS}")
    try:
        rows = parse_export(doc["export"])
    except ValueError as exc:
        raise TrialError(f"the export is invalid: {exc}") from None
    fresh = json.loads(json.dumps(derived(rows, seed, BOOTSTRAP_REPS)))
    stored = report["derived"]
    if json.dumps(fresh, sort_keys=True) != json.dumps(stored, sort_keys=True):
        # name only the sections replay knows: a key from the file reaches the
        # terminal otherwise, control characters and all
        differ = sorted(
            k
            for k in fresh
            if not isinstance(stored, dict)
            or json.dumps(fresh[k], sort_keys=True)
            != json.dumps(stored.get(k, "<absent>"), sort_keys=True)
        )
        unexpected = len(set(stored) - set(fresh)) if isinstance(stored, dict) else 0
        if unexpected:
            differ.append(f"{unexpected} unexpected field(s)")
        raise TrialError("the export does not reproduce the report: " + ", ".join(differ))
    notes = []
    if report.get("python") != platform.python_version():
        notes.append("replayed under a different Python version than the report's")
    return {"ok": True, "streams": fresh["streams"], "notes": notes}


def purge_targets(trial_db: Path) -> list[Path]:
    path = trial_db.expanduser()
    return [p for p in (path, *(Path(f"{path}{s}") for s in _SIDECARS)) if p.exists()]


def purge(trial_db: Path) -> list[Path]:
    targets = purge_targets(trial_db)
    for target in targets:
        target.unlink()
    return targets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--freeze", action="store_true", help="end the burn-in; write the trial record"
    )
    mode.add_argument(
        "--status", action="store_true", help="progress toward the frozen target (read-only)"
    )
    mode.add_argument("--purge", action="store_true", help="delete the trial DB (needs --yes)")
    mode.add_argument(
        "--preflight", action="store_true", help="the analysis checks alone (no outcome, no arm)"
    )
    mode.add_argument("--analyze", action="store_true", help="estimate, once the preflight passes")
    mode.add_argument(
        "--replay",
        type=Path,
        metavar="ANALYSIS",
        help="recompute an --analyze document's numbers from its export",
    )
    parser.add_argument("--yes", action="store_true", help="confirm --purge")
    parser.add_argument("--holdout-rate", type=float, help="planned holdout_rate (--freeze)")
    parser.add_argument("--target", type=int, help="target assigned eligible memories (--freeze)")
    parser.add_argument("--trial-db", type=Path, default=DEFAULT_TRIAL_DB)
    parser.add_argument("--feedback-db", type=Path, default=DEFAULT_FEEDBACK_DB)
    parser.add_argument("--projects-dir", type=Path, default=DEFAULT_PROJECTS_DIR)
    parser.add_argument("--claude-settings", type=Path, default=DEFAULT_CLAUDE_SETTINGS)
    parser.add_argument("--stats-retention-days", type=int)
    args = parser.parse_args(argv)
    try:
        if args.purge:
            targets = purge(args.trial_db) if args.yes else purge_targets(args.trial_db)
            verb = "deleted" if args.yes else "would delete (pass --yes)"
            for target in targets:
                print(f"{verb}: {target}")
            if not targets:
                print("nothing to delete")
            return 0
        if args.preflight:
            result = preflight(args.trial_db, args.feedback_db)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["ok"] else PREFLIGHT_FAILED_EXIT
        if args.analyze:
            print(json.dumps(analyze(args.trial_db, args.feedback_db), sort_keys=True, indent=1))
            return 0
        if args.replay is not None:
            print(json.dumps(replay(args.replay), sort_keys=True))
            return 0
        if args.status:
            print(json.dumps(status(args.trial_db, args.feedback_db), sort_keys=True))
            return 0
        if args.freeze:
            if args.holdout_rate is None or args.target is None:
                parser.error("--freeze needs --holdout-rate and --target")
            result = freeze(
                args.trial_db, args.feedback_db, holdout_rate=args.holdout_rate, target=args.target
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        summary = extract(
            args.trial_db,
            args.feedback_db,
            args.projects_dir,
            claude_settings=args.claude_settings,
            stats_retention_days=args.stats_retention_days,
        )
        print(json.dumps(summary.__dict__, sort_keys=True))
        return 0
    except (TrialError, RuntimeError) as exc:
        print(f"stm_trial: refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
