"""Snapshot generator for the navigation bench corpus (``tests/bench/fixtures/nav/``).

Takes this repository's own documentation (Apache-2.0) at the current commit,
clips any document whose cleaned text exceeds ``MAX_CLEANED`` at the latest
``## `` heading that keeps it under, and draws ``SPANS_PER_DOC`` evidence
spans from the cleaned text with a per-document seed. Offsets are into the
text the proxy actually serves (read back through structured progressive
delivery), not into the raw file.

Questions are written by hand into ``meta.json`` after the spans are drawn.
Re-running keeps a question whose probe id and offsets are unchanged and
blanks the rest. Unlike the ``s05`` generator this is a snapshot tool, not a
reproducible build — the sources keep changing — so the committed fixture is
pinned by the hashes in ``meta.json`` instead (``test_bench_nav.py``).

Regenerate::

    uv run python -m tests.bench.fixtures._generators.nav
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ...bench_qa.nav import (
    CLEANED_MAX,
    CLEANED_MIN,
    FIXTURE_DIR,
    NotProgressive,
    SPAN_MAX,
    SPAN_MIN,
    SPANS_PER_DOC,
    read_cleaned,
    sha256,
)

REPO = Path(__file__).resolve().parents[4]
SOURCES = {
    "readme": "README.md",
    "caching": "docs/caching.md",
    "selection-telemetry": "docs/selection-telemetry.md",
    "compression": "docs/compression.md",
    "configuration": "docs/configuration.md",
    "surfacing": "docs/surfacing.md",
}
# A fence may sit inside a blockquote; a backtick fence's info string has no backtick.
_QUOTE = re.compile(r"^(?: {0,3}>\s?)+")
_FENCE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)\s*$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$|^\s*\|\s*:?-+:?\s*\|\s*$")


async def _cleaned(raw: str) -> str | None:
    """The served cleaned text, or None when it fits the budget whole (too short)."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            return await read_cleaned(Path(tmp), raw)
        except NotProgressive:
            return None


def _lines(text: str) -> list[tuple[int, str, bool]]:
    """``(offset, line, in_code)`` per line; fences close only on a run of the
    same character at least as long as the opener."""
    out: list[tuple[int, str, bool]] = []
    fence: str | None = None
    pos = 0
    for line in text.splitlines(keepends=True):
        bare = _QUOTE.sub("", line, count=1)
        match = _FENCE.match(bare)
        if fence is None and match:
            fence = match.group(1)
            out.append((pos, line, True))
        elif fence is not None:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence):
                if not bare[match.end() :].strip():
                    fence = None
            out.append((pos, line, True))
        else:
            out.append((pos, line, False))
        pos += len(line)
    return out


def h2_offsets(text: str) -> list[int]:
    return [pos for pos, line, code in _lines(text) if not code and line.startswith("## ")]


async def clip(raw: str) -> tuple[str, str | None]:
    """``(raw, cleaned)``, clipped at an ``## `` heading if the cleaned text is too long.

    ``cleaned`` is None when the text is short enough to be served whole, which
    is always below ``CLEANED_MIN``.
    """
    cleaned = await _cleaned(raw)
    if cleaned is None or len(cleaned) <= CLEANED_MAX:
        return raw, cleaned
    for offset in reversed(h2_offsets(raw)):
        head = raw[:offset]
        cleaned = await _cleaned(head)
        if cleaned is None or len(cleaned) <= CLEANED_MAX:
            return head, cleaned
    raise ValueError("no heading keeps the document under the limit")


def _is_table(line: str) -> bool:
    return line.lstrip().startswith("|") or bool(_TABLE_RULE.match(line))


def eligible_paragraphs(text: str) -> list[tuple[int, int]]:
    """Prose paragraphs: blank-line bounded, no code (fenced or indented), heading,
    table or HTML line, ``SPAN_MIN``..``SPAN_MAX`` characters. A paragraph holds
    no heading line, so it lies inside one section."""
    out: list[tuple[int, int]] = []
    para: list[tuple[int, str, bool]] = []

    def flush() -> None:
        if not para:
            return
        start = para[0][0]
        end = para[-1][0] + len(para[-1][1].rstrip("\r\n"))
        bare = [(_QUOTE.sub("", line, count=1), code) for _, line, code in para]
        bad = any(
            code
            or line.startswith(("    ", "\t"))
            or line.lstrip().startswith(("#", "<"))
            or _is_table(line)
            or bool(_SETEXT.match(line))
            for line, code in bare
        )
        if not bad and SPAN_MIN <= end - start <= SPAN_MAX:
            out.append((start, end))
        para.clear()

    for item in _lines(text):
        _, line, code = item
        if not code and not line.strip():
            flush()
            continue
        para.append(item)
    flush()
    return out


def draw_spans(name: str, cleaned: str) -> list[tuple[int, int]]:
    pool = eligible_paragraphs(cleaned)
    rng = random.Random(f"e3-nav:{name}")
    return sorted(rng.sample(pool, SPANS_PER_DOC))


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout.strip()


async def build(existing: dict[str, Any] | None) -> dict[str, Any]:
    commit = _git("rev-parse", "HEAD")
    dirty = _git("status", "--porcelain", "--", *SOURCES.values())
    if dirty:
        raise SystemExit(f"source docs differ from HEAD {commit}; commit or stash them:\n{dirty}")
    old_probes: dict[str, dict[str, Any]] = {}
    for doc in (existing or {}).get("documents", []):
        for probe in doc["probes"]:
            old_probes[probe["id"]] = probe
    documents = []
    for name, rel in SOURCES.items():
        raw_full = (REPO / rel).read_text(encoding="utf-8").replace("\r\n", "\n")
        raw, cleaned = await clip(raw_full)
        if cleaned is None or len(cleaned) < CLEANED_MIN:
            size = "served whole" if cleaned is None else f"cleaned {len(cleaned)}"
            print(f"skip {name}: {size} < {CLEANED_MIN}")
            continue
        probes = []
        for k, (start, end) in enumerate(draw_spans(name, cleaned), 1):
            pid = f"{name}-{k}"
            span_sha = sha256(cleaned[start:end])
            old = old_probes.get(pid, {})
            keep = (old.get("start"), old.get("end"), old.get("span_sha256")) == (
                start,
                end,
                span_sha,
            )
            probes.append(
                {
                    "id": pid,
                    "start": start,
                    "end": end,
                    "span_sha256": span_sha,
                    "question": old.get("question", "") if keep else "",
                }
            )
        (FIXTURE_DIR / f"{name}.md").write_text(raw, encoding="utf-8", newline="\n")
        documents.append(
            {
                "name": name,
                "file": f"{name}.md",
                "source_path": rel,
                "source_commit": commit,
                "clipped": raw != raw_full,
                "raw_sha256": sha256(raw),
                "cleaned_sha256": sha256(cleaned),
                "cleaned_chars": len(cleaned),
                "probes": probes,
            }
        )
    return {"schema_version": 1, "documents": documents}


def main() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = FIXTURE_DIR / "meta.json"
    existing = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else None
    meta = asyncio.run(build(existing))
    meta_path.write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    for doc in meta["documents"]:
        print(f"{doc['name']}: cleaned {doc['cleaned_chars']}, clipped={doc['clipped']}")


if __name__ == "__main__":
    main()
