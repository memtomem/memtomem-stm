# Compression Strategies

For file-backed settings, see the
[Proxy Configuration Reference](reference/proxy-config.md). For operational
diagnostics and tuning, see [Operations](guides/operations.md).

memtomem-stm has 10 compression strategies. The CLI's `--compression` flag exposes 5 of them (`auto`, `none`, `truncate`, `selective`, `hybrid`); the remaining five are selected via the config file. The default is `auto`, which lets `auto_select_strategy()` pick per response.

```mermaid
flowchart TD
    R["upstream response<br/>(after CLEAN)"] --> A{"strategy ==<br/>'auto'?"}
    A -->|no| Fixed["use configured<br/>strategy directly"]
    A -->|yes| J{"valid JSON?"}
    J -->|"list ≥ 20 items"| SP["schema_pruning"]
    J -->|"dict w/ arrays ≥ 20"| SP
    J -->|"dict w/ ≥ 3<br/>nested dicts/lists"| EF["extract_fields"]
    J -->|"other JSON"| Tr["truncate"]
    J -->|no| MD{"≥ 4 headings?"}
    MD -->|"+ HTTP methods<br/>(GET/POST/…)"| Sk["skeleton"]
    MD -->|"≥ 5 headings<br/>+ ≥ 5K chars"| H["hybrid"]
    MD -->|no| Code{"≥ 6 code fences<br/>+ ≥ 5K chars?"}
    Code -->|yes| H
    Code -->|no| Tr
    Fixed --> Out["compressed<br/>response"]
    SP --> Out
    EF --> Out
    Sk --> Out
    H --> Out
    Tr --> Out
```

> **Note**: `progressive`, `llm_summary`, and `selective` are **never** chosen by `auto` — they're opt-in only because they change the agent interaction pattern (progressive needs `stm_proxy_read_more`; selective needs `stm_proxy_select_chunks`; `llm_summary` adds external API latency).

| Strategy | Best for | Description |
|----------|----------|-------------|
| **auto** (default) | All responses | Content-aware: picks the best strategy per response based on content type |
| **hybrid** | Large structured docs | Preserves first ~5K chars + TOC for the remainder |
| **selective** | Large structured data | 2-phase: returns TOC only, then retrieve selected sections on demand |
| **truncate** | Simple limiting | Section-aware for markdown (minimum representation for ALL sections, then enriches by relevance); query-aware budget allocation when `_context_query` is provided; cuts the long top-level strings of a [JSON object](#truncate-on-a-json-object-with-long-strings) and keeps its keys |
| **extract_fields** | JSON configs | Keeps top-level keys with nested structure + first values, shortening values to fit. A top-level string with no room is left out as `"..."`. At very small budgets trailing keys, or the whole object, are dropped |
| **schema_pruning** | Large JSON arrays | Recursive pruning: first 2 + last 1 items sampled per array |
| **skeleton** | API docs | All headings + first content line per section |
| **progressive** | Large any-type content | Zero information loss: stores full content, delivers in chunks on demand via `stm_proxy_read_more` |
| **llm_summary** | High-value content | Calls an external LLM (OpenAI / Anthropic / Ollama) to summarize |
| **none** | Passthrough | No compression (cache only) |

JSON-aware tiers emit strict JSON after compression. If Python parses upstream
extension tokens such as `NaN`, `Infinity`, or `-Infinity`, STM maps those
non-finite numeric values to `null` before any tier re-serializes the payload.
Responses that already fit the budget still pass through unchanged.

### Truncate on a JSON object with long strings

Cutting `{"stdout": …, "exit_code": 1, "error": …}` after its first characters would drop the exit code and the error. For an object of two or more keys, `truncate` instead cuts the top-level strings that take more than 80 characters when STM writes them as JSON (quotes and escapes such as `\n` count, non-ASCII text is not escaped) and returns JSON with every key, every shorter value, and every nested object or array whole. A large nested value therefore leaves less room for the strings. An object whose values are all objects has its own path, which shares the budget among its keys. Several such strings share the room evenly: what a shorter one does not need goes to the others. It cuts the text by position, as for any other text, when the object, written with a space after each `,` and `:`, does not fit even with `"..."` for each such string, when it has no such string, when a top-level number takes more than 80 characters, when it is nested more than 512 levels deep, or when writing the JSON again would change it: a duplicate key, a lone surrogate, or a number such as `9007199254740993.0`, `1e400` or `1.00`. Because the result usually fills its budget or comes within a few characters of it, a hybrid tail or a failed LLM summary that is cut this way may no longer be replaced by a first chunk with a `stm_proxy_read_more` key. For the same reason `mms hook` can replace Bash output that it left as it was when the cut ended below `min_retention`. Output whose lines repeat keeps its own rule, which shows the lines that differ. The [retention ladder](#progressive-fallback-ladder) still applies to the result.

## The SDK's text copy in `structuredContent`

The Python MCP SDK gives a tool annotated `-> str` an `outputSchema` that
requires one string property, `result`, and sends
`structuredContent: {"result": <the text>}` beside the text block. On `legacy`
delivery, when a successful response meets the conditions below, STM puts the
compressed text in that `result` too, so the client does not also receive the
full body. STM keeps the wrapper and does not drop it, because a client that
validates against the advertised `outputSchema` rejects a result with no
`structuredContent`. The value is the compressed upstream text only. Surfaced
memories and index notices stay in the text blocks.

STM rewrites the value only when all of these hold:

- the response has exactly one text block and no other blocks, and
  `structuredContent` is exactly `{"result": <that text>}`, compared as the SDK
  decoded them, before STM escapes lone surrogates;
- the tool's `outputSchema` has the SDK's shape when STM assembles the
  response: `type` `object`, `required` `["result"]`, `properties` holding
  only `result`, which has `type` `string` and at most a `title`, and at most a
  `title` beside those on the object (any string);
- no tool listing that this STM proxy installed, at connect, reconnect or a
  `tools/list_changed` refresh, gave a tool under the same client-visible name
  (`<prefix>__<tool>`) a schema without that shape, or no schema. A client
  validates against whichever listing it holds, which can be an older one, so
  such a name keeps the upstream value for as long as the proxy runs (across
  its internal stop and start, not across a new proxy), even after the SDK's
  schema comes back or another upstream tool takes the name. Past 4,096 such
  names the rewrite is off for every tool for as long as the proxy runs;
- the connection the call was dispatched on is still the one STM holds when it
  assembles the response, and the name checked above is the one the call was
  dispatched under. A call in flight across an internal stop and start keeps
  the upstream value;
- the compressed text is strictly shorter, in characters, than the text after
  cleaning and `max_upstream_chars`. Equal or longer output keeps the upstream
  value: a response compression returned whole, one that only cleaning or
  `max_upstream_chars` shortened, or a progressive first chunk whose footer
  makes it longer than the text. Fitting `max_result_chars` alone does not
  decide it; a progressive response under the budget is still rewritten when
  its first chunk is shorter than the text.

STM cannot tell this copy apart from a tool that deliberately returns the same
string in both fields under that schema. A per-tool `compression: none` turns
this rewrite off for such a tool; cleaning and `max_upstream_chars` still apply
to its text, and lone surrogates in `structuredContent` are still escaped.

A response that carries this copy and whose text compression shortened is not
stored in the response cache, whether its copy was rewritten or kept. A stored
kept copy would hand the full body to a later call made after the tool gained
the SDK's schema. A response that carries the copy but was not shortened is
cached as before.

The text is carried twice, in the text block and in `result`. The text budget
applies to the text, and the size of the whole message on the wire is not
bounded by it. Because the check counts characters, the serialized value can be
larger in bytes than the original when the compressed text has more characters
that JSON escapes or that take more bytes in UTF-8.

Compression rewrites no other `structuredContent`; it still goes through the
handling every response gets, such as escaping lone surrogates. On `structured`
delivery a response that carries `structuredContent` takes the preservation
path described under [Structured chunk delivery](#structured-chunk-delivery).

## Selective Compression (2-phase)

**Phase 1** — STM parses the response into sections and returns a compact TOC:

```json
{
  "type": "toc",
  "selection_key": "abc123def456",
  "format": "json",
  "total_chars": 50000,
  "ttl_seconds_remaining": 300,
  "entries": [
    {"key": "README", "type": "heading", "size": 200, "preview": "..."},
    {"key": "src/main.py", "type": "heading", "size": 5000, "preview": "..."}
  ],
  "hint": "Call stm_proxy_select_chunks(key='abc123def456', sections=[...]) to retrieve."
}
```

The `ttl_seconds_remaining` field tells the agent how many seconds it has to retrieve sections before the stored content expires. Each successful call to `stm_proxy_select_chunks` resets the TTL; a selection that
matches no section, or that does not fit the structured delivery budget, leaves it
unchanged. The TTL is the selection's own: tools that share a pending store with a
different `pending_ttl_seconds` neither shorten nor extend it.

When `compression` resolves to `selective` — set on the tool, on the server, or through a global `default_compression` the server does not override — the proxied tool description includes a convention suffix (`| TOC response: use stm_proxy_select_chunks`) so the agent knows to expect a TOC and which tool to call. The suffix is part of the advertised description and is budgeted with it: under a `max_description_chars` too small to hold it — below 54 for this suffix — it is dropped whole rather than cut. See [Advertised tool descriptions](reference/proxy-config.md#advertised-tool-descriptions).

The TOC is budget-aware on the standalone SELECTIVE path. When the full
80-character previews would exceed `max_chars`, STM shrinks only the per-entry
preview cap and keeps every entry listed so all sections remain retrievable by
key. At very high section counts, the zero-preview TOC envelope can still exceed
the budget; entries are not dropped because that would break the two-phase
selection contract.

**Phase 2** — Agent calls `stm_proxy_select_chunks` to retrieve only the sections it needs.

```mermaid
sequenceDiagram
    autonumber
    actor Agent
    participant STM as SelectiveCompressor
    participant Store as PendingStore

    Agent->>STM: tool call (large response)
    STM->>STM: parse into sections
    STM->>Store: save full sections (key=abc123, ttl=300s)
    STM-->>Agent: TOC only<br/>{key, entries[], hint}
    Note over Agent: agent decides which sections matter
    Agent->>STM: stm_proxy_select_chunks(key=abc123, sections=["src/main.py","README"])
    STM->>Store: fetch by key
    Store-->>STM: full sections
    STM-->>Agent: only the requested sections
    Note over Store: TTL expires → eviction
```

Auto-detects format: JSON dicts (parsed by keys), JSON arrays (parsed by index), Markdown (parsed by headings), plain text (parsed by paragraphs).

Pending selections are stored for 5 minutes (max 100 concurrent), then auto-evicted. For multi-instance deployments, switch to SQLite-backed pending storage via the `PendingStore` protocol.

With `pending_store: "sqlite"`, a response that matches one of STM's credential patterns is not written to the file. Two texts are checked: the response as STM received it, and the row as it would be written. The call then degrades as it does when the store fails: SELECTIVE and HYBRID return a boundary-aware truncation (`selective→truncate_on_sensitive` / `hybrid→truncate_on_sensitive` in metrics), and PROGRESSIVE returns the full cleaned response (`progressive→passthrough_on_sensitive`). Under `delivery_format: "structured"` the result is held to the serialized budget: the SELECTIVE/HYBRID truncation is shortened until its serialized MCP result fits, and a PROGRESSIVE passthrough that does not fit is replaced by the same fitted truncation (the metrics label stays `passthrough`); either returns `budget_exceeded` when no truncation fits. A PROGRESSIVE passthrough that fits is returned unchanged, and legacy delivery always returns it in full. Neither is cached. Email addresses are not credential patterns and do not trigger this. A credential that matches only after decoding, and only in a form the compressor does not write, is not caught: for example a JSON-escaped label (`\u0070assword`) under a nested object, which the compressor writes under the flattened key `db.password`. The default `pending_store: "memory"` writes no file and is unaffected.

## Hybrid Compression

Combines immediate access with selective retrieval:

```mermaid
flowchart TB
    subgraph Resp["hybrid response"]
        Head["HEAD<br/>(first 5000 chars)<br/><br/><b>immediately available</b>"]
        TOC["TOC of remaining content<br/>• Section A — 2K chars<br/>• Section B — 8K chars<br/>• Section C — 35K chars<br/>…"]
        Head --- TOC
    end
    Resp -->|agent reads| Quick["quick scan"]
    Resp -.->|"stm_proxy_select_chunks(<br/>key, sections=['B'])"| Detail["full Section B"]
```

Configurable per server:

```json
{
  "upstream_servers": {
    "docs": {
      "prefix": "docs",
      "compression": "hybrid",
      "hybrid": {
        "head_chars": 5000,
        "tail_mode": "toc",
        "head_ratio": 0.6,
        "min_toc_budget": 200,
        "min_head_chars": 100
      }
    }
  }
}
```

| Field | Default | Description |
|-------|---------|-------------|
| `head_chars` | 5000 | Target characters for the preserved head section |
| `tail_mode` | `"toc"` | How to compress the tail (`"toc"` or `"truncate"`) |
| `head_ratio` | 0.6 | Fraction of budget allocated to head when total budget is tight |
| `min_toc_budget` | 200 | Minimum characters reserved for the tail TOC/truncation |
| `min_head_chars` | 100 | Absolute minimum head size — if the budget can't fit this, falls back to truncate |

If the assembled head plus TOC tail exceeds the configured budget, Hybrid first
tries to fit the TOC tail structurally so any surviving JSON envelope remains
parseable. If no valid fitted TOC can be produced, it falls back to whole-response
truncation instead of raw-slicing the TOC mid-object.

With `tail_mode: "toc"` the proxied tool description also carries a convention
suffix (`| Head+TOC: use stm_proxy_select_chunks`), since the response can
require retrieval just as the selective path does — however `hybrid` was
*configured*, including through a global `default_compression`. (`auto`
resolving to hybrid at runtime is not configuration and carries no suffix; see
[Advertised tool descriptions](reference/proxy-config.md#advertised-tool-descriptions).)
`tail_mode: "truncate"` gets
no suffix — that response is self-contained. As on the other paths the suffix is
budgeted with the description and dropped whole under a cap too small to hold
it; see [Advertised tool
descriptions](reference/proxy-config.md#advertised-tool-descriptions).

## Progressive Delivery (cursor-based)

Inspired by how Claude Code reads files progressively (150 lines at a time), progressive delivery stores the full cleaned content and delivers it in chunks on demand — **zero information loss**.

```mermaid
sequenceDiagram
    participant Agent
    participant STM as memtomem-stm
    participant Store as PendingStore

    Agent->>STM: tool call (large response)
    STM->>Store: store full content (key=abc123)
    STM-->>Agent: chunk 1 (0-4000) + footer<br/>{key, has_more, hint}
    Agent->>STM: stm_proxy_read_more(key=abc123, offset=4000)
    STM->>Store: fetch content
    STM-->>Agent: chunk 2 (4000-8000)
    Agent->>STM: stm_proxy_read_more(key=abc123, offset=8000)
    STM->>Store: fetch content
    STM-->>Agent: final chunk (has_more=false)
```

Every non-final chunk includes a metadata footer with remaining headings/structure hints and a `ttl` field so the agent can decide whether to continue reading and how urgently:

```
---
[progressive: chars=0-4000/50000 | remaining=46000 | has_more=True | ttl=1800s]
[Remaining: "Configuration", "API Reference", ...]
[-> stm_proxy_read_more(key="abc123", offset=4000)]
```

Heading positions are indexed once per stored response, including empty results.
A compressed index is stored separately from TTL metadata and removed with the
response. Existing entries acquire it on their first valid read; SQLite persists
it across restart. Reads decode the compact index and inspect only the search path
and up to five displayed headings, including when clients alternate between keys.
Indexes are limited to 100,000 candidates (2 MB decoded) and 128 KiB encoded.
Responses exceeding either limit retain the original suffix-scan behavior; a stored
fallback marker prevents repeated index-building attempts. These limits bound index
storage and decoding, not the existing cost of loading the response body.

A successful `stm_proxy_read_more` lookup renews an unexpired response's sliding
TTL. Expiry is checked before renewal: an age equal to or greater than the stored
TTL returns the existing missing/expired response, and a late read cannot revive
it. A zero TTL expires immediately; when content remains, the initial chunk explains
that follow-up reads are unavailable instead of showing a read-more command.
Publication cleanup uses each stored response's own TTL, so another tool's shorter
or longer TTL does not change its lifetime.
Size/recency eviction remains a separate limit. The `ttl` field is omitted on the
last chunk (`has_more=False`).

**Behavior change (#1155):** absent, malformed, or non-object progressive metadata or an
explicit invalid TTL is treated as missing/expired without renewal. TTL must be a
finite nonnegative number, not a boolean or string. A valid legacy metadata object
without `ttl_seconds` retains the 1,800-second default, measured from the backend's
stored last-access time. Memory uses its monotonic clock; SQLite uses wall time,
including after restart.

All processes sharing a SQLite pending-store file must upgrade/restart together:
an older process can still apply its publishing tool's TTL to other responses.
Valid existing rows are preserved; no blanket purge is required. These rules
apply to progressive responses, not SELECTIVE pending selections, and TTL is not
a guarantee of secure deletion of database pages.

| Feature | Selective | Progressive |
|---------|-----------|-------------|
| Access pattern | By name (random) | By offset (sequential) |
| Requires structure | Yes (headings/JSON keys) | No (any content) |
| Information loss | None (section-level) | None (full content) |
| Use case | "Show me the Config section" | "Read through this file" |

```json
{
  "upstream_servers": {
    "docs": {
      "prefix": "docs",
      "compression": "progressive",
      "progressive": {
        "chunk_size": 4000,
        "max_stored": 200,
        "ttl_seconds": 1800,
        "include_structure_hint": true
      }
    }
  }
}
```

The `progressive` block is **optional**: setting `"compression": "progressive"` without it applies the defaults shown above (`chunk_size` 4000, `max_stored` 200, `ttl_seconds` 1800, `include_structure_hint` true).

Progressive is **opt-in only** — `auto` strategy never selects it because it changes the agent interaction pattern (requires calling `stm_proxy_read_more`). When it is selected — on the tool, on the server, or through a global `default_compression` — the proxied tool description includes a convention suffix (`| Chunked: use stm_proxy_read_more for more`) so the agent knows to expect chunked delivery. Like the selective suffix, it is budgeted with the description and dropped whole under a cap too small to hold it — see [Advertised tool descriptions](reference/proxy-config.md#advertised-tool-descriptions).

> **Note**: Memory surfacing (Stage 3) on progressive delivery is **mode-aware**. It runs on the first chunk when `injection_mode` is `append` or `section` — both modes preserve the `PROGRESSIVE_FOOTER_TOKEN` concat invariant that `stm_proxy_read_more` relies on. It is **skipped only for `prepend`**, which would shift character offsets for subsequent `stm_proxy_read_more` calls.

## Progressive Fallback Ladder

When the compression ratio guard detects that a strategy cut below the dynamic retention floor (`min_result_retention`), it uses a three-tier fallback ladder.

A short result is not always a cut one. A strategy that writes JSON again drops `\uXXXX` escapes and indentation, so it can return a complete object far below the floor. When the response is a JSON object, array or string and the result is the same JSON, the ladder does not run and the call is not counted as a violation. This is about the compression stage: surfaced memories and an indexing notice are still added afterwards, as they are for any other result. The check is strict: a number written differently (`1.00` and `1.0`), a duplicate key, `NaN` or `Infinity` sends the result to the ladder.

```mermaid
flowchart TD
    V{"ratio < floor?"} -->|no| OK["keep compressed result"]
    V -->|yes| J{"same JSON as<br/>the response?"}
    J -->|yes| OK
    J -->|no| S{"strategy ==<br/>selective?"}
    S -->|yes| Skip["no fallback<br/>(TOC is intentionally compact)"]
    S -->|no| Size{"content ><br/>chunk_size?"}
    Size -->|yes| T1["Tier 1: progressive<br/>(zero-loss, best-effort)"]
    Size -->|no| H{"≥ 3 headings?"}
    T1 -->|success| Done["progressive_fallback<br/>+ mode-aware surfacing"]
    T1 -->|failure| H
    H -->|yes| T2["Tier 2: hybrid<br/>(structure-preserving)"]
    H -->|no| T3["Tier 3: truncate<br/>(guaranteed floor)"]
    T2 -->|"ratio ≥ floor"| Done2["hybrid_fallback"]
    T2 -->|"still below"| T3
    T3 --> Done3["truncate_fallback"]
```

**Tier 1 — Progressive (zero-loss)**: Stores the full cleaned content and returns the first chunk with `stm_proxy_read_more` instructions and TTL. The agent can retrieve remaining content on demand. Only attempted when content exceeds `chunk_size` (default 4000 chars) — smaller content fits in one chunk and progressive adds no value.

**Tier 2 — Hybrid (structure-preserving)**: Applies `HybridCompressor` (head + TOC) at the effective budget. Fires when content has ≥ 3 markdown headings but is too small for progressive chunking. Preserves document structure (head section + table of contents) instead of a blunt truncation. If the hybrid output still falls below the retention floor, falls through to Tier 3.

**Tier 3 — Truncate (guaranteed floor)**: Falls back to boundary-aware `TruncateCompressor` at the effective budget. This is lossy but immediate, and always succeeds. Fires when progressive and hybrid aren't applicable or fail.

The metrics `compression_strategy` field records the full transition path (e.g. `"hybrid→progressive_fallback"`, `"truncate→hybrid_fallback"`, or `"skeleton→truncate_fallback"`) so the three tiers can be audited independently via SQL.

In the proxy pipeline, the minimum retained length is rounded up to a whole character.
Plain-text truncation (including schema-pruning and skeleton fallbacks)
chooses sentence or word boundaries only when they meet that minimum; otherwise it
uses the available character budget. A minor boundary shortfall therefore does not
change the response into a multi-call delivery.

### Per-tool retention floor

An explicit tool floor overrides the server floor, which overrides the global
size-based policy. `min_result_retention: 0` disables only the inherited global
floor; a positive server/tool override still applies. A server/tool
`retention_floor: 0` explicitly disables preservation at that level, while `null`
inherits.

By default, the retention floor scales dynamically with response size (< 1KB → 90%, < 3KB → 75%, < 10KB → 65%, else → `min_result_retention`). You can override this per server or per tool:

```json
{
  "upstream_servers": {
    "docs": {
      "prefix": "docs",
      "retention_floor": 0.5,
      "tool_overrides": {
        "get_page": { "retention_floor": 0.4 }
      }
    }
  }
}
```

The auto-tuner (`stm_admin(action="tuning_recommendations")`) does not recommend `retention_floor`: each of its recommendations names `max_result_chars` or `compression`.

## LLM Compression

Routes through an external LLM for intelligent summarization:

```json
{
  "upstream_servers": {
    "docs": {
      "prefix": "docs",
      "compression": "llm_summary",
      "llm": {
        "provider": "openai",
        "model": "gpt-4.1-mini",
        "api_key": "sk-...",
        "base_url": "",
        "max_tokens": 500,
        "llm_timeout_seconds": 60.0,
        "privacy_scan_enabled": true,
        "system_prompt": "Summarize concisely, preserving key information. Under {max_chars} chars."
      }
    }
  }
}
```

Providers: `openai`, `anthropic`, `ollama`. `base_url` (default `""`) overrides the provider endpoint — required to point `ollama` at a non-default host, and how OpenAI/Anthropic get aimed at a compatible gateway. `llm_timeout_seconds` (default 60.0; must be finite) bounds the per-call LLM wait. On timeout, privacy-pattern hit, circuit-breaker open, or any other API failure, compression falls back to `TruncateCompressor` and records the strategy as `llm_summary→{timeout,privacy,circuit_breaker,llm_error}_fallback` in `proxy_metrics` for observability. A successful call whose summary still exceeds `max_chars` is clamped by the same truncation and recorded as `llm_summary→llm_overlength_fallback` — the model overshot the length instruction; the endpoint is fine, so the circuit breaker is unaffected. A call whose summary comes back empty or whitespace-only falls back to the truncated **original** text — same class as overshoot (the endpoint answered; the model produced nothing usable), so the breaker is likewise unaffected. The compressor reports `llm_empty`, but the **recorded** strategy is whatever the pipeline settles on: the retention ratio guard runs afterwards, so if the truncated fallback is still below the floor, and is not the same JSON as the response, the ladder replaces it and the row reads (for example) `llm_summary→progressive_fallback` instead. The row shows the compressor's reason only when the fallback is kept: it clears the floor, it is the same JSON as the response, or no floor is set. Without that label such a call returned the empty string through the success path, destroying the payload while booking a successful compression.

### Local Ollama setup

Install Ollama using its [official platform guide](https://docs.ollama.com/quickstart), then make sure the local API is running. The macOS and Windows apps normally start it for you; otherwise run:

```bash
ollama serve
```

Pull only the models needed by the features you enable:

```bash
# relevance_scorer.scorer="embedding"
ollama pull nomic-embed-text

# example model for llm_summary compression
ollama pull qwen3:4b
```

LLM compression has no implicit Ollama configuration. Select it explicitly and name the model you pulled:

```json
{
  "upstream_servers": {
    "docs": {
      "prefix": "docs",
      "compression": "llm_summary",
      "llm": {
        "provider": "ollama",
        "model": "qwen3:4b",
        "base_url": "http://localhost:11434"
      }
    }
  }
}
```

Verify the read-only model inventory, then run the complete setup verdict:

```bash
curl http://localhost:11434/api/tags
mms doctor
```

`mms doctor` reads `/api/tags` only when an effective config enables the embedding scorer or Ollama-backed `llm_summary`. It never runs inference or pulls models. A dead endpoint or missing configured model is a `FAIL`. For a remote Ollama server, set the relevant `embedding_base_url` or `llm.base_url`, and run `ollama pull` on that remote host rather than on the STM machine.

> **`api_key` is validated eagerly.** Every `llm` block in the config is validated when the config loads — for `provider: openai` / `anthropic`, a missing `api_key` (and missing `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` env var) fails the load even if nothing currently selects the `llm_summary` strategy. The same rule applies to the reserved extraction block used by custom `ProxyManager(index_engine=...)` integrations. This keeps startup fail-fast for configurations that do use an LLM. Don't leave placeholder `llm` blocks you aren't using — remove them, or point them at `provider: ollama` (no key required).

Credential-bearing content (API keys, passwords, provider tokens, JWTs, private keys) is auto-detected and **never** sent to external LLMs — falls back to local truncation. This scan is governed by `privacy_scan_enabled` (default `true`); an operator who flips `compression: llm_summary` gets the protection without remembering a second knob. Email addresses alone do **not** trigger this fallback: they appear in ordinary compressible content (git logs, issue threads, contact pages), and routing on them silently degraded the chosen strategy to truncation. Emails remain protected where storage is at stake — surfacing query persistence hashes any query matching the full sensitive set (credentials *and* emails) before it reaches disk.

> **Disabling the scan (`privacy_scan_enabled: false`) sends raw upstream responses to the LLM provider unscanned.** Set it off only when the response body is known to be sensitive-free, or for a self-hosted provider you trust (e.g. local Ollama). To catch an accidental flip, `ProxyManager.start()` logs a startup **WARNING** naming each enabled LLM site (compression and, in library mode, extraction) and the destination when the scan is off — but only for **external** destinations: OpenAI/Anthropic always qualify, Ollama only on a non-loopback `base_url`, so the common local-Ollama-with-scan-off setup stays silent (`is_external_destination()`, #610). Only an explicit `compression: llm_summary` is flagged, not `auto` (which resolves at runtime).

`LLMCompressor` holds a single `httpx.AsyncClient` for the life of the instance. `ProxyManager` caches one compressor per active `llm` config and swaps it (awaiting `close()` on the old one) whenever the config changes at runtime, so integrators generally do not need to manage it directly. A standalone `await compressor.compress(...)` returns `LLMCompressionResult(text, fallback_reason)`, keeping the reason attached to that call even when calls overlap. If you construct an `LLMCompressor` standalone, `await compressor.close()` before discarding it to release the client.

## Query-Aware Compression

When an agent provides `_context_query` in tool arguments, compression allocates budget proportionally to section relevance instead of fixed top-down order. This preserves more information from query-relevant sections.

```json
{
  "relevance_scorer": {
    "scorer": "bm25",
    "embedding_provider": "ollama",
    "embedding_model": "nomic-embed-text",
    "embedding_base_url": "http://localhost:11434",
    "embedding_timeout": 10.0,
    "embedding_cache_size": 256,
    "privacy_scan_enabled": true
  }
}
```

| Scorer | Latency | Cross-language | Dependencies |
|--------|---------|----------------|--------------|
| `bm25` (default) | <1ms | No | None |
| `embedding` | 5-50ms | Yes | Ollama / OpenAI |

**What leaves the machine under `embedding`.** Each scoring pass sends the context query and, for every section, its title and the first 500 characters of its body to `embedding_base_url` — the provider's endpoint, or whatever host you point it at. `bm25` sends nothing. With `privacy_scan_enabled` on (the default), a pass is scored with BM25 instead, and nothing is sent, when the query, a section as sent, a whole section, or the response the sections were taken from matches a credential pattern (API keys, passwords, provider tokens, JWTs, private keys — the set the LLM compressor uses; email addresses alone do not count). The whole pass falls back, not only the matching section, because BM25 and embedding scores are on different scales. The response is screened as well as the sections because SELECTIVE and SCHEMA_PRUNING score a JSON key and its value as separate pieces, which can hide a `"password": "…"` pair from a per-section check; the response is read with its JSON string escapes decoded, so a label written as `\u0070assword` counts too. These passes do not count as a `scorer_fallback`: that metric records an endpoint that failed.

> **Disabling the scan (`privacy_scan_enabled: false`) sends that text to the endpoint unscanned.** Turn it off only for an endpoint you trust with it, such as a local Ollama. When `scorer` is `embedding`, the scan is off and `embedding_base_url` is not a loopback host, the proxy logs a **WARNING** naming the destination — at startup and again whenever a config edit rebuilds the scorer into that state. A local endpoint stays silent, whatever `embedding_provider` says.

### Measuring whether queries arrive

Query-aware compression does nothing for a call that carries no query, so the proxy records whether one arrived. A live proxied call that the proxy records as successful, and whose upstream result has at least one text block (an empty block counts), stores `agent` or `none` in the `context_query_source` column of `proxy_metrics`: `agent` when the call's `_context_query` was a string with something other than whitespace in it, `none` otherwise. The row stores only that fact, not the query's text. `mms stats` reports it under the MCP figures:

```text
Context query supplied on 3 of 120 observed live MCP responses (2.5%)
```

- **Observed** means a retained MCP row that carries the value. A response delivered as a structured delivery frame and one whose text blocks bypassed compression carry it. A call recorded as an error (whether the upstream failed or the proxy did while handling the result), an upstream result with no text block (an empty, image-only or `structuredContent`-only result) and a row written by a version before the column do not, and `mms hook` rows never do. The number can therefore be lower than the block's `calls`.
- **Only live responses count.** A cache hit writes no row. `_context_query` is part of the cache key, so the same arguments under a different query are a different cache entry.
- **It says a query arrived, not that it was used.** Whether a scorer ran depends on the path the response took; a response within its budget, for one, runs none.
- **It is not in `--all-time`.** The figure covers only the MCP rows still in the metrics database `mms stats` reads.

The line counts the observed rows of every client that writes to this metrics DB (`--tool` narrows it to a tool name, across servers), including calls made before a client received a tool list that advertises the argument (`advertise_context_query`). It is not a rate for one client or for the period since a setting changed.

`RelevanceScorer` protocol (`proxy/relevance.py`) enables custom scorer implementations. `EmbeddingScorer` uses sync httpx to call embedding APIs with automatic BM25 fallback on error.

> **OpenAI provider requires `OPENAI_API_KEY`.** When `embedding_provider: "openai"`, `EmbeddingScorer` reads the API key from the `OPENAI_API_KEY` environment variable. Missing or empty keys produce HTTP 401 from the OpenAI endpoint and trigger the BM25 fallback. Ollama (the default) needs no key.

## Per-Server and Per-Tool Overrides

```json
{
  "upstream_servers": {
    "github": {
      "prefix": "gh",
      "compression": "hybrid",
      "max_result_chars": 16000,
      "tool_overrides": {
        "search_code": {
          "compression": "selective",
          "max_result_chars": 8000
        },
        "get_file_contents": {
          "compression": "none"
        }
      }
    }
  }
}
```

## Model-Aware Ceilings

`consumer_model` applies conservative, one-directional ceilings. It can reduce
an effective budget for a known small-context model, but it never raises an
explicitly configured limit and does not choose a strategy or context window.

```bash
export MEMTOMEM_STM_PROXY__CONSUMER_MODEL=claude-sonnet-4
```

| Setting | Known model at ≤32K | Known model above 32K | Unknown or unset model |
|---------|---------------------|-----------------------|------------------------|
| Proxy `max_result_chars` | `min(context_tokens × context_budget_ratio × chars_per_token, configured default_max_result_chars)` | Same formula and configured ceiling | Configured `default_max_result_chars` |
| Surfacing `max_injection_chars` | `min(configured value, 1500)` | Configured value | Configured value |
| Surfacing `max_results` | `min(configured value, 2)` | Configured value | Configured value |
| `context_window_size` | Configured value | Configured value | Configured value |
| Compression strategy | Configured/content-selected value | Configured/content-selected value | Configured/content-selected value |

With the defaults (`context_budget_ratio=0.05`, `chars_per_token=3.5`, and a
16,000-character configured ceiling), a known 32K model gets a proxy budget of
5,600 characters. A 200K model remains capped at 16,000. A zero calculated
model budget falls back to the configured ceiling rather than suppressing the
response.

Model names are prefix-matched against the runtime registry, so a dated name
such as `claude-sonnet-4-20250514` can match its base entry. The proxy-level
`consumer_model` propagates to surfacing only when surfacing has no explicit
consumer model of its own.


## Measuring progressive delivery

New MCP compression rows measure the initial response text, including compression
footers but before surfacing, for both explicit `progressive` and progressive
fallback. This is an initial-delivery reduction, not a full-interaction saving.
Surfaced memories, later index annotations, non-text content, and MCP envelope
metadata are not counted. `mms stats` excludes follow-up reads.

Older explicit progressive rows counted the entire cleaned response, whereas
fallback rows counted the first chunk. Those historical values stay in the totals
and are not rewritten. `mms stats` reports a successful MCP row that contributes
size but has no accounting stamp as unclassified legacy accounting, and the text
and `--json` `measurement` description then say the saved ratio may mix
incompatible measurements. Error rows and rows with no recorded size are not
counted as unclassified; they carry no progressive basis. On a database written
before the `is_error` column existed, every sized row counts, since errors cannot
be told apart. The warning lasts while those rows remain in the retained history.

Use `stm_admin(action="progressive_stats")` for recorded initial and follow-up
payload volumes. A payload is the content slice a read delivered, measured by the
chunker itself, so content that happens to contain the progressive footer token is
counted correctly. Repeated or overlapping reads count again, including a follow-up
at offset zero. A read past the end or with an unknown key delivers nothing and
records nothing. These volumes exclude footers and surfaced text; they cannot be
added directly to initial-response totals as a full wire-size measurement.
Legacy read events without an explicit creation/follow-up marker are reported as
unclassified. Tracking is best-effort: disabled tracking, failed writes, expiry,
and retention purges can leave gaps. Missing telemetry does not prove zero use,
and the observed volumes do not establish end-to-end token or cost savings.

The auto-tuner's average compression ratio, and the over-generous budget advice
that rests on it, reads only successful MCP rows recorded on this accounting basis.
A tool whose history is entirely unclassified reports no average and gets no
ratio-based budget advice until new calls accumulate; its violation-rate and
strategy advice are unchanged. The report states how many classified calls the
average covers.


## Structured chunk delivery

Set `delivery_format: "structured"` globally, on an upstream, or on a tool
(closest override wins). The default stays `legacy`. Progressive, selective and
hybrid publishers remember this choice on the key; a later configuration reload
does not change that key's default. Continuation tools can override it with
`response_format`. Exact TOC keys select sections; displayed names and STM IDs
do not participate in lookup.

For an eligible text-only response, initial delivery places STM JSON in the text
block. A continuation returns that JSON in text plus `structuredContent`:

```json
{"result":"STM progressive delivery","stm":{"schema_version":1,"kind":"progressive","offset_unit":"unicode_codepoint","payload":{"key":"example","source_format":"text","content":"actual content","offset":0,"next_offset":14,"total_chars":200,"has_more":true,"ttl_seconds_remaining":1800}}}
```

`stm.payload` contains the actual content and control fields. Body text may
contain the legacy footer token without affecting structured reconstruction.
Concatenate progressive `content` fields exactly and use each `next_offset`
unmodified. Offsets, limits and Markdown source ranges count
Unicode code points, not UTF-8 bytes or JavaScript UTF-16 code units. Selection
records include exact keys, internal IDs, JSON paths/value types or Markdown
heading/source ranges. Hybrid records add the tail's `source_offset` to source
ranges so they still refer to the full document. JSON paths are arrays of object
keys and integer array indexes. Old rows without those facts report incomplete metadata;
no provenance is invented.

Upstream `structuredContent`, non-text blocks and existing annotated-block
preservation paths are not replaced by an STM envelope. They pass through their
preservation path without a new STM key. Each text block is cleaned separately,
and the total text, including any truncation notice, is capped at the tool's
character budget. Native structured/non-text fields and block metadata remain
intact, subject to the whole-message `max_upstream_bytes` guard; their size is
not covered by the STM envelope budget below. These preservation paths skip
compression, surfacing, indexing and caching, and are excluded from tuner
profiles. Changing `delivery_format` rotates the response-cache fingerprint.
This avoids relying on undocumented client choices between text and structured
data. Surfacing and index notices
are separate optional `stm.supplements` fields, never text appended outside JSON.

If an SDK version cannot project its negotiated wire format, legacy service
continues and structured requests return `unsupported_sdk_wire_format` rather
than claiming an unmeasured serialized budget. Optional legacy wire metrics
remain unmeasured in that case.

The structured base budget measures the serialized MCP result before optional
surfacing/index notices, including JSON escapes and both representations on
continuations. It includes the negotiated SDK wire surface: modern clients'
serverInfo metadata and resultType, and legacy clients' field filtering.
`chunk_size`/`limit` are source-character upper bounds: a chunk
can be shortened to fit. A TOC that cannot fit without dropping keys falls back
to progressive delivery. A budget too small for one progressing envelope returns
`budget_exceeded`. A non-final progressive key is published only when its owned
continuation can also fit a progressing response. Result-level upstream metadata
uses the initial budget only. The text block's `annotations` and `_meta` are
repeated on each continuation that serves upstream text (not on a read at or
past the end), so such a structured continuation reserves their serialized size
from the full derived tool budget it retains. Metadata over about 64 KiB of UTF-8
JSON is not kept for continuations: the first response carries it, the rest do
not. The bound is approximate near the limit, since it is counted before the SDK
serializes the metadata.
With `max_result_tokens` and `token_estimation_mode: "unicode"`, the cleaned
response's estimated token density derives one character cap before any retention
floor. Structured frames use the smaller of that cap and the configured static
character conversion, both for compression and serialized-result fitting. Initial
upstream metadata is reserved from that cap; the full cap is stored for owned
continuations, which reserve the repeated text block metadata from it. Lossless
TOC/progressive delivery does not widen this limit to meet a lossy-content
retention floor. This is an estimated token budget, not a
model-specific tokenizer guarantee.
Selective and hybrid (`tail_mode: "toc"`) responses short enough to return
unchanged do so only when that serialized result also fits; JSON escaping can
push a response past the budget its character count meets. Otherwise they build
a TOC like longer responses. This holds for an empty text block and for a
response within `max_result_tokens` as well. The budget reserves the upstream
metadata the result keeps (result `_meta`, text-block annotations), so when that
metadata leaves no room for even an empty result, the call returns
`budget_exceeded`, as progressive delivery does.

Only these key-publishing strategies (progressive, selective, and hybrid with
`tail_mode: "toc"`) are held to the serialized budget. The other strategies
compress to their character budget as in legacy delivery (`none` does not
compress), so JSON escaping or retained upstream metadata can take their
serialized result past `max_result_chars`.
Hybrid TOCs are fitted with their head and complete key set before any pending
store publication or eviction. Entries marked `inline: true` contain their full
section; fitting shortens only non-inline previews. When the table still does
not fit, a few shorter heads are tried, sized from the overshoot and ending at
`min_head_chars`; the text a head gives up joins the tail's first section. This
is best effort: moving a heading into the tail adds an entry, so a shorter head
can fit where none of the tried ones did. If no tried head fits the complete
inline contents and all keys, publication falls back to progressive delivery,
still within the budget. Tail headings are
read from the whole response, so a head that ends inside a code block or
mid-line does not change which tail lines are headings.

Structured TOCs have more per-entry overhead than legacy TOCs because they carry
chunk identity and source metadata. Capacity therefore depends on section count,
key lengths and head size, not only document length. For example, at a 16,000
character budget with retention disabled, 5,000 head characters and short section
labels with 30 lines of `body text line` each, structured hybrid switches to
progressive delivery at 60 sections and structured selective at 70; legacy TOCs
still fit at 120 sections. These are fixture examples, not fixed section limits.
The fallback keeps the source recoverable, but clients use cursor reads instead
of section selection.

Selection continuations never truncate chosen sections: ask
for fewer keys or `response_format: "legacy"` if they exceed their stored budget.
Nonstandard JSON values, duplicate keys and unrepresentable JSON paths use
progressive delivery in structured mode. Documents that do not parse as JSON
follow ordinary Markdown or paragraph detection, including logs and badge-led
text starting with `[` or templates starting with `{`. Paragraph selections
report `metadata_complete: false` and do not invent JSON paths or source ranges.
Explicit `hybrid.tail_mode: "truncate"` remains
ordinary lossy compression without a TOC key, with its configured retention floor;
`delivery_format` does not turn that choice into a chunk publisher.
Privacy refusal and store failure keep their
existing safe fallback behavior, and those degraded results remain uncached.
Proxied-tool errors put the STM error envelope in text only, so they do not
conflict with an upstream `outputSchema`. Owned continuation errors retain both
representations. A live key's stored format also controls section-mismatch and
invalid-cursor errors when `response_format` is omitted; invalid requests do not
renew its TTL. A live-key mismatch reports `no_matching_sections`, while an
inactive selection reader reports `unavailable`; neither means the key expired.
Missing/expired keys report `missing_or_expired`. With no live key and no
explicit format, legacy errors remain the default. Explicit
`response_format: "legacy"` preserves legacy errors.

### Accounting and compatibility

Legacy `initial_response_v1` rows keep their original measurement. Structured
rows use `initial_structured_v1`, record `delivery_format`, and count serialized
base-result characters. `mms stats` and runtime stats report a separate
`structured_delivery` group; their byte/character totals are not combined into
a single legacy saved ratio. The tuner's `avg_ratio`/`ratio_count` intentionally
exclude structured-envelope rows as well: transport size is not retained source
content. Structured-only profiles therefore have no content-retention ratio.
Final `wire_bytes` count the complete MCP tool
result, including supplements, text and structured representations, but exclude
JSON-RPC framing. Progressive stats expose initial/follow-up wire bytes and a
count of measured reads; NULL/older observations are not invented. These are
transport observations, not billed token savings.

A nullable `metadata_json` column holds selective/hybrid metadata; progressive
presentation metadata extends existing `__meta__`, keeping TTL authoritative
there. Unsupported presentation metadata does not cause deletion or renewal.
Explicit legacy reads can still use valid payloads. Only actual expiry or the
existing invalid-body/invalid-TTL policy can remove a row.

The v3 heading index uses `__heading_index_v3__`; the old key remains compatible
(`scan` on new entries). Old and new readers therefore do not ping-pong one
index between versions. Fallback scanning starts at the document beginning to
recover fence state. Upgrade all processes sharing a pending DB together.
Stop the old daemon for this configuration before upgrading, then start the
new daemon: protocol v9 separates identity-safe peers from old scrubbers.
Memory-backed keys do not survive restart; SQLite recovery retains valid keys.

Structured delivery puts the complete payload in JSON text. STM-owned
continuations also provide the matching `structuredContent`, so consumers can
use either representation. Native upstream fields are preserved separately;
a field reaching the MCP wire does not establish that a client forwards it to
its model. Consumers that need native structured data in text should arrange a
matching text representation with the upstream server.

The default remains legacy; a default change is a separate release decision.
