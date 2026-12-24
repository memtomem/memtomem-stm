# Configuration Reference

## Choose a reference

- [Environment variables](reference/environment-variables.md): root,
  surfacing, formation, hook, daemon, Langfuse, and OTLP settings
- [Proxy JSON](reference/proxy-config.md): upstreams, compression, cache,
  telemetry, exposure, and toolgraph
- [Surfacing behavior](surfacing.md): retrieval gates, feedback, tuning, and
  diagnostics
- [Compression behavior](compression.md): strategy selection and fallback

This page retains the detailed legacy sections and anchors used by existing
links. The split references above are the faster entrypoints for new readers.

> **Configuration-source boundary:** `stm_proxy.json` is parsed strictly as a
> `ProxyConfig`. Root, surfacing, formation, hook, daemon, Langfuse, and OTLP
> settings are
> environment/default-only; adding those blocks to the JSON file has no
> effect. The proxy `consumer_model` propagation into surfacing budget
> resolution is the documented exception.
>
> `mms hook` does not read the JSON's `metrics.db_path` or `metrics.max_history`:
> it takes both from its environment, so a metrics database set only in the file
> that names another file than the hook's is not the one the hook writes to. See
> [native hooks: Metrics and privacy](guides/native-hooks.md#metrics-and-privacy).

memtomem-stm combines two configuration domains:

```mermaid
flowchart LR
    Env["env vars<br/>MEMTOMEM_STM_*"] -->|highest| Merge["effective config"]
    File["~/.memtomem/<br/>stm_proxy.json<br/>(ProxyConfig only)"] -->|proxy fields| Merge
    Defaults["pydantic-settings<br/>defaults"] -->|baseline| Merge
    Merge --> STM["STM runtime"]
```

1. **Environment variables** — root/process settings and all surfacing,
   formation, hook, daemon, Langfuse, and OTLP settings; proxy fields can also
   be overridden here.
2. **Config file** — `~/.memtomem/stm_proxy.json`, parsed as `ProxyConfig`
   only and hot-reloaded for supported fields.
3. **Defaults** — baseline values for both domains.

Layering applies per field, including inside an upstream server: setting
`MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<NAME>__<FIELD>` overrides that one
field and, when the settings are built, the file supplies the rest of the
server, provided its entry, with the override's top-level fields replacing the
file's, validates. See the
[environment variable reference](reference/environment-variables.md) for that
condition and for how `<NAME>` is matched.

For most quick-start scenarios you can ignore the config file entirely and use the [CLI](cli.md) (`mms add ...`) plus a few env vars.

## Environment Variables

All settings use the `MEMTOMEM_STM_` prefix with `__` for nesting.

### General

```bash
export MEMTOMEM_STM_DATA_DIR=~/.memtomem  # daemon handshakes, ownership locks, detached log
export MEMTOMEM_STM_LOG_LEVEL=WARNING   # DEBUG | INFO | WARNING | ERROR | CRITICAL
```

Controls `logging.basicConfig()` level for all `memtomem_stm.*`
loggers.  Default `WARNING`.  Read once at startup — restart to
apply changes. Below `WARNING`, INFO/DEBUG records from other loggers
(MCP SDK, HTTP clients) are kept out of the server's and daemon's logs
unless `MEMTOMEM_STM_LOG_DEPENDENCIES` is set, and logged tracebacks
withhold exception messages unless `MEMTOMEM_STM_LOG_EXCEPTION_TEXT` is
set; see [Environment variables](reference/environment-variables.md).

```bash
export MEMTOMEM_STM_LOG_FILE=~/.memtomem/stm.log   # opt-in rotating file log
```

Adds a rotating file handler alongside stderr (the server otherwise
logs to stderr only, which an MCP client captures or drops). File
created `0o600`, parent dir `0o700`; rotates at 2 MiB with 3 backups.
Unset (default) keeps stderr-only logging. `mms health` prints where a
newly started server would log (the configured, probed destination —
not the running server's live handler) and flags a configured path that
isn't writable. A path that can't be opened degrades to a stderr
warning, not a crash.

```bash
export MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true   # opt in
```

When set to `true`, advertises the `stm_admin` tool, which dispatches STM's
eight observability / admin actions (`proxy_stats`, `proxy_health`,
`proxy_cache_clear`, `surfacing_stats`, `selection_stats`,
`compression_stats`, `progressive_stats`, `tuning_recommendations`) behind
one schema — see [MCP Tools](cli.md#mcp-tools-5-default--2-opt-in--proxied).
When unset or `false`, `stm_admin` is not registered with the MCP server, so
eager-loading clients (e.g. OpenAI Codex CLI) pay nothing for it.  The five model-facing tools
(`stm_proxy_describe_tool`, `stm_proxy_read_more`, `stm_proxy_select_chunks`,
`stm_surfacing_feedback`, `stm_compression_feedback`) stay advertised
regardless.  Read once at import — restart to apply changes.  Claude Code
defers MCP tool schemas via its own `ToolSearch` mechanism so this flag
has no practical effect there; it's primarily useful for eager-loading
clients that lack a per-server `disabled_tools` filter of their own.

```bash
export MEMTOMEM_STM_ALWAYS_LOAD_FEEDBACK_TOOL=true   # opt in
```

Set it where STM's server process gets its environment — for an MCP client,
the `env` block of STM's server entry. Off by default. When `true`, STM adds
`_meta: {"anthropic/alwaysLoad": true}` to `stm_surfacing_feedback` only, which
Claude Code reads as "load this tool upfront" instead of deferring it behind tool
search; with tool search active, `"alwaysLoad": false` on the server entry still
keeps it deferred. Read once at start — restart STM to
apply a change. What it costs and where it applies:
[MCP Tools](reference/mcp-tools.md#loading-the-feedback-tool-upfront).

### Proxy

```bash
export MEMTOMEM_STM_PROXY__ENABLED=true
export MEMTOMEM_STM_PROXY__DEFAULT_COMPRESSION=auto
export MEMTOMEM_STM_PROXY__DEFAULT_MAX_RESULT_CHARS=16000
export MEMTOMEM_STM_PROXY__DELIVERY_FORMAT=legacy   # or "structured": see compression.md#structured-chunk-delivery
export MEMTOMEM_STM_PROXY__MAX_UPSTREAM_CHARS=10000000   # OOM guard before compression
export MEMTOMEM_STM_PROXY__MAX_UPSTREAM_BYTES=41943040   # whole MCP result envelope (40 MiB)
export MEMTOMEM_STM_PROXY__MIN_RESULT_RETENTION=0.65
export MEMTOMEM_STM_PROXY__CONSUMER_MODEL=claude-sonnet-4
export MEMTOMEM_STM_PROXY__CONTEXT_BUDGET_RATIO=0.05
export MEMTOMEM_STM_PROXY__CHARS_PER_TOKEN=3.5
export MEMTOMEM_STM_PROXY__MAX_DESCRIPTION_CHARS=4000
export MEMTOMEM_STM_PROXY__STRIP_SCHEMA_DESCRIPTIONS=false
export MEMTOMEM_STM_PROXY__LOCK_TIMEOUT_SECONDS=30.0
export MEMTOMEM_STM_PROXY__CACHE__ENABLED=true
export MEMTOMEM_STM_PROXY__CACHE__DEFAULT_TTL_SECONDS=3600
export MEMTOMEM_STM_PROXY__CACHE__DB_PATH=~/.memtomem/proxy_cache.db
export MEMTOMEM_STM_PROXY__CACHE__MAX_ENTRIES=10000
export MEMTOMEM_STM_PROXY__METRICS__ENABLED=true
export MEMTOMEM_STM_PROXY__METRICS__DB_PATH=~/.memtomem/proxy_metrics.db
export MEMTOMEM_STM_PROXY__METRICS__MAX_HISTORY=10000
export MEMTOMEM_STM_PROXY__PROGRESSIVE_READS__ENABLED=true
export MEMTOMEM_STM_PROXY__PROGRESSIVE_READS__DB_PATH=~/.memtomem/stm_feedback.db

# Relevance scorer (query-aware compression)
export MEMTOMEM_STM_PROXY__RELEVANCE_SCORER__SCORER=bm25           # "bm25" or "embedding"
export MEMTOMEM_STM_PROXY__RELEVANCE_SCORER__EMBEDDING_PROVIDER=ollama
export MEMTOMEM_STM_PROXY__RELEVANCE_SCORER__EMBEDDING_MODEL=nomic-embed-text
export MEMTOMEM_STM_PROXY__RELEVANCE_SCORER__EMBEDDING_BASE_URL=http://localhost:11434
export MEMTOMEM_STM_PROXY__RELEVANCE_SCORER__PRIVACY_SCAN_ENABLED=true  # credential screen before sending

# Required when embedding_provider="openai" — the scorer reads this from the
# environment and falls back to BM25 with an HTTP 401 if missing.
export OPENAI_API_KEY=sk-...

# Compression feedback (learning signal for auto-tuner)
export MEMTOMEM_STM_PROXY__COMPRESSION_FEEDBACK__ENABLED=true
export MEMTOMEM_STM_PROXY__COMPRESSION_FEEDBACK__DB_PATH=~/.memtomem/stm_feedback.db
```

### Surfacing

```bash
export MEMTOMEM_STM_SURFACING__ENABLED=true
export MEMTOMEM_STM_SURFACING__USE_DAEMON=false          # true = share daemon LTM across standalone mms processes
export MEMTOMEM_STM_SURFACING__WARMUP_ENABLED=true          # background LTM warm-up at startup (#664); false = lazy-only first-use start
export MEMTOMEM_STM_SURFACING__MIN_SCORE=0.017
export MEMTOMEM_STM_SURFACING__MAX_RESULTS=3
export MEMTOMEM_STM_SURFACING__MIN_RESPONSE_CHARS=5000
export MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS=3.0         # cold-start escape hatch: raise past the LTM child's model-load time (#664)
export MEMTOMEM_STM_SURFACING__RERANK=false                # per-call core rerank: false = bypass (default), true = force, none = server config decides; sent only when the core advertises it (core #1766)
export MEMTOMEM_STM_SURFACING__FEEDBACK_ENABLED=true
export MEMTOMEM_STM_SURFACING__AUTO_TUNE_ENABLED=true
export MEMTOMEM_STM_SURFACING__AUTO_TUNE_SCORE_FLOOR=0.005
export MEMTOMEM_STM_SURFACING__AUTO_TUNE_SCORE_CEILING=0.05
export MEMTOMEM_STM_SURFACING__CONTEXT_TOOLS='{}'          # per-tool query templates / fixed min_score
export MEMTOMEM_STM_SURFACING__CONTEXT_WINDOW_SIZE=0       # 0=disabled; >0 expands ±N adjacent chunks
export MEMTOMEM_STM_SURFACING__CONSUMER_MODEL=claude-sonnet-4  # auto-scales max_results + max_injection_chars
export MEMTOMEM_STM_SURFACING__DEDUP_TTL_SECONDS=604800    # 7 days; 0 to disable cross-session dedup
export MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH=~/.memtomem/stm_feedback.db

# LTM connection (transport/command are defaults; ltm_mcp_args defaults to [] — value below is an illustrative override)
export MEMTOMEM_STM_SURFACING__LTM_MCP_TRANSPORT=stdio
export MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND=memtomem-server
export MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS='["--config","/etc/memtomem.json"]'

# Network LTM service instead of stdio
export MEMTOMEM_STM_SURFACING__LTM_MCP_TRANSPORT=streamable_http
export MEMTOMEM_STM_SURFACING__LTM_MCP_URL=https://ltm.example/mcp
export MEMTOMEM_STM_SURFACING__LTM_MCP_HEADERS='{"Authorization":"Bearer ..."}'
```

See [Surfacing → Surfacing Controls](surfacing.md#surfacing-controls) for the complete table of fields and defaults.

### PostToolUse Hook

`mms hook` bridges built-in `PostToolUse` events into STM surfacing, available
for Claude Code, Codex CLI, Cursor, and Kimi Code (`mms hook --host <name>`
at runtime, or `mms hook install --host <name>` to register it with a host —
see [docs/cli.md](cli.md#mms-hook--built-in-tool-bridge--per-host-registration)).
It is independent of the MCP proxy path and is configured with
`MEMTOMEM_STM_HOOK__*`. A daemon flag on the registered command
(`--use-daemon` / `--no-daemon`, which `mms hook install` writes unless given
`--inherit-runtime-env`) takes precedence over `MEMTOMEM_STM_HOOK__USE_DAEMON`;
see the [hook CLI reference](reference/cli-hooks.md#mms-hook).

```bash
export MEMTOMEM_STM_HOOK__USE_DAEMON=true              # default: warm daemon path
export MEMTOMEM_STM_HOOK__COMPRESSION__MIN_RETENTION=0.65 # passthrough below 65%
export MEMTOMEM_STM_DAEMON__MAX_PENDING_REQUESTS=32    # bounded shared surfacing queue
export MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS=2.5
export MEMTOMEM_STM_HOOK__FALLBACK=skip                # skip | cold
export MEMTOMEM_STM_HOOK__AUTO_SPAWN=true
export MEMTOMEM_STM_HOOK__METRICS_ENABLED=true          # size/timing-only rows; inspect with mms stats --source hook
export MEMTOMEM_STM_HOOK__RECORD_FEEDBACK_EVENTS=false # rating prompt / feedback loop off by default; telemetry event rows are still recorded (digest query)

# Built-in Bash stdout compression is opt-in, separate from surfacing, and
# Claude Code only — native output replacement ports to no other host. It also
# needs a registration that passes `--host claude` (what
# `mms hook install --host claude --apply` writes). A bare `mms hook` never
# replaces output; on a call routed to the Claude adapter that compression
# would have attempted it says so in a `systemMessage` and on stderr. Unsafe
# or failed results and replacements retaining under 65% of the original are
# passed through unchanged.
# With defaults, replacement is therefore possible only while the compressed
# result is at least 65% of the original: approximately 16,000-24,615 chars.
# Larger output intentionally passes through because native hooks have no
# lossless `read_more` retrieval channel.
export MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED=false
export MEMTOMEM_STM_HOOK__COMPRESSION__MAX_CHARS=16000

# Direct-read allowlist knob; comma-separated *canonical* tool names
# (read,grep,glob,shell,web_fetch,write,edit), not a host's native spelling.
# Each host adapter maps its native names (Claude Read/Bash) to these, so one
# allowlist works across hosts.
export MEMTOMEM_STM_HOOK_SURFACE_TOOLS=read,grep,glob,shell
```

`fallback=skip` returns `{}` immediately when the daemon is unavailable.
`fallback=cold` runs the older in-process path, which can pay LTM startup cost
inside the hook call. Neither applies when the daemon answers that it is busy
or that the request ran out of time: that call surfaces nothing, with no
fallback and no spawn request. Surfacing (LTM context injection for read-like
built-ins) is the only capability that ports to non-Claude hosts, and each
host carries its own runtime caveat — see
[docs/cli.md → `mms hook install`](cli.md#install--uninstall--per-host-registration)
for the current per-host status. Hook compression only targets Claude Code's
Bash stdout so later `Edit` operations are not broken by replacing file
reads.

### Surfacing Daemon

`mms daemon` keeps a local LTM connection warm for `mms hook` and, when
`MEMTOMEM_STM_SURFACING__USE_DAEMON=true`, standalone proxy surfacing. The
standalone default remains a private direct adapter. Shared mode auto-spawns a
missing daemon, passes the current call through unchanged until ready, and
never falls back to a private LTM child.

```bash
export MEMTOMEM_STM_DAEMON__HOST=127.0.0.1
export MEMTOMEM_STM_DAEMON__IDLE_TIMEOUT_SECONDS=900
export MEMTOMEM_STM_DAEMON__MAX_PENDING_REQUESTS=32      # admitted at once; more = busy
export MEMTOMEM_STM_DAEMON__MAX_CONCURRENT_LTM_OPS=4     # 1 = serialized daemon
export MEMTOMEM_STM_DAEMON__ALLOW_NON_LOOPBACK=false     # escape hatch, see below
```

`max_pending_requests` is how many hook or standalone surfacing requests the
daemon admits at once. A request beyond it is answered `busy` straight away and
surfaces nothing; `queue.busy_rejections` in `mms daemon status` counts them.

Ahead of admission sits a fixed budget that is not configurable: the daemon
holds at most 64 connections whose first frame, the one carrying the auth token,
it has not finished reading. When a connection arrives with 64 already in that
state, the oldest of them is closed without a reply, even if its client has
already sent the frame. A real client sends its frame as soon as it connects, so
this takes a burst of more than 64 simultaneous connections, idle sockets
holding the slots, or a daemon too busy to read frames as fast as they arrive. A
dropped request is not told `busy`: the hook treats it as an unreachable daemon,
so `hook.fallback` applies (`skip` surfaces nothing, `cold` searches
in-process), and the spawn `hook.auto_spawn` requests does nothing while the
daemon holds its lock; standalone surfacing returns no results for that call, as
for any failed round trip. `mms daemon status` counts these as
`queue.pre_auth_evictions` (`pre_auth_evictions=` on the text `queue:` line).

`max_concurrent_ltm_ops` is how many admitted requests may hold the LTM session
at once. Requests beyond it wait while their client deadline runs, so a low
value makes a burst charge each arrival the wait ahead of it; a value above the
LTM's own parallel capacity only moves that queue into the LTM process, where an
overrun has the RPC cancelled mid-flight, spending the LTM's time on an answer
nobody reads. Watch
`queue.in_flight` against `queue.concurrency` in `mms daemon status` before
changing it.

The daemon binds loopback and authenticates requests with a per-start token,
not network ACLs. A non-loopback `host` (including `0.0.0.0` and `""`, which
bind every interface) is rejected at config load unless
`allow_non_loopback=true` is set — see [SECURITY.md](../SECURITY.md) for the
rationale. `idle_timeout_seconds=0` pins the daemon until explicitly stopped.

### Langfuse Tracing (optional)

```bash
pip install "memtomem-stm[langfuse]"
# or with uv:
uv pip install "memtomem-stm[langfuse]"

export MEMTOMEM_STM_LANGFUSE__ENABLED=true
export MEMTOMEM_STM_LANGFUSE__PUBLIC_KEY=pk-lf-...
export MEMTOMEM_STM_LANGFUSE__SECRET_KEY=sk-lf-...
export MEMTOMEM_STM_LANGFUSE__HOST=https://cloud.langfuse.com   # or http://localhost:3000 for self-hosted
export MEMTOMEM_STM_LANGFUSE__SAMPLING_RATE=1.0                # 0.0–1.0, fraction of calls to trace
```

When enabled, every proxy tool invocation is wrapped in a `proxy_call` Langfuse
observation with nested clean, compress, and surface spans. A custom library
integration that supplies `ProxyManager(index_engine=...)` can additionally emit
an index span; the bundled `mms` server does not wire that stage.

Setting `MEMTOMEM_STM_LANGFUSE__ENABLED=true` without first installing the `[langfuse]` extra raises a `ValueError` at startup (fail-fast since v0.1.16) — install the extra first, or leave `enabled=false` / unset. The old silent-disable-with-WARNING behavior is gone, so a typo in your config no longer leaves tracing quietly off.

### OTLP Span Export (optional)

```bash
pip install "memtomem-stm[otlp]"
# or with uv:
uv pip install "memtomem-stm[otlp]"

export MEMTOMEM_STM_OTLP__ENABLED=true
export MEMTOMEM_STM_OTLP__ENDPOINT=http://localhost:4318   # or a full .../v1/traces URL
export MEMTOMEM_STM_OTLP__SAMPLING_RATE=1.0                # 0.0–1.0
export MEMTOMEM_STM_OTLP__FLUSH_TIMEOUT_SECONDS=5          # whole-shutdown budget
```

Exports STM's spans over OTLP/HTTP to any OpenTelemetry collector, with real
trace/span ids and real parentage (`proxy_call` → `upstream_rpc` and the
pipeline stages). Attributes are body-free by construction: no response
content, no error messages, no tool arguments.
Independent of Langfuse — both can run at once. Same fail-fast contract as
above: `ENABLED=true` without the extra, or with a malformed endpoint, raises
at startup. Full key list, attribute vocabulary and degradation policy:
[otlp-export.md](otlp-export.md).

## Config File: `~/.memtomem/stm_proxy.json`

Representative configuration (see the linked reference for omitted fields):

```json
{
  "enabled": true,
  "default_max_result_chars": 16000,
  "default_compression": "auto",
  "max_upstream_chars": 10000000,
  "max_upstream_bytes": 41943040,
  "min_result_retention": 0.65,
  "consumer_model": "",
  "context_budget_ratio": 0.05,
  "chars_per_token": 3.5,
  "max_description_chars": 4000,
  "host_description_cap": null,
  "strip_schema_descriptions": false,
  "recover_upstream_description": false,
  "lock_timeout_seconds": 30.0,
  "upstream_servers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/home/user"],
      "prefix": "fs",
      "transport": "stdio",
      "compression": "auto",
      "max_result_chars": 8000,
      "retention_floor": null,
      "max_retries": 3,
      "reconnect_delay_seconds": 1.0,
      "max_reconnect_delay_seconds": 30.0,
      "connect_timeout_seconds": 30.0,
      "call_timeout_seconds": 90.0,
      "overall_deadline_seconds": 180.0,
      "circuit_max_failures": 3,
      "circuit_reset_seconds": 60.0,
      "max_description_chars": 4000,
      "strip_schema_descriptions": false,
      "cleaning": {
        "strip_html": true,
        "deduplicate": true,
        "collapse_links": true
      },
      "selective": {
        "json_depth": 1,
        "min_section_chars": 50,
        "max_pending": 100,
        "pending_ttl_seconds": 300,
        "pending_store": "memory",
        "pending_store_path": "~/.memtomem/pending_selections.db"
      },
      "hybrid": {
        "head_chars": 5000,
        "tail_mode": "toc",
        "head_ratio": 0.6
      },
      "progressive": {
        "chunk_size": 4000,
        "max_stored": 200,
        "ttl_seconds": 1800
      },
      "tool_overrides": {
        "read_file": {
          "description_override": "Read a file through the STM proxy",
          "compression": "progressive",
          "retention_floor": 0.5
        },
        "internal_debug": {
          "hidden": true
        }
      }
    },
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "prefix": "gh",
      "env": { "GITHUB_TOKEN": "ghp_xxx" },
      "compression": "auto",
      "max_result_chars": 16000,
      "tool_overrides": {
        "search_code": {
          "compression": "selective",
          "max_result_chars": 8000
        },
        "delete_repository": {
          "expose_in_profiles": ["explore"]
        }
      }
    }
  },
  "cache": {
    "enabled": true,
    "db_path": "~/.memtomem/proxy_cache.db",
    "default_ttl_seconds": 3600,
    "max_entries": 10000,
    "tool_annotation_policy": "conservative"
  },
  "relevance_scorer": {
    "scorer": "bm25",
    "embedding_provider": "ollama",
    "embedding_model": "nomic-embed-text",
    "embedding_base_url": null,
    "embedding_timeout": 10.0,
    "embedding_cache_size": 256,
    "privacy_scan_enabled": true
  },
  "metrics": {
    "enabled": true,
    "max_history": 10000
  },
  "compression_feedback": {
    "enabled": true,
    "db_path": "~/.memtomem/stm_feedback.db",
    "retention_days": 90
  },
  "progressive_reads": {
    "enabled": true,
    "db_path": "~/.memtomem/stm_feedback.db",
    "retention_days": 90
  },
  "selection_telemetry": {
    "enabled": false,
    "path": "~/.memtomem/stm_selection_log.jsonl",
    "sample_rate": 1.0,
    "max_bytes": 50000000,
    "max_backups": 3
  },
  "tool_relevance": {
    "enabled": true,
    "top_n": 20,
    "ranker": "bm25"
  },
  "exposure": {
    "profile": "strict",
    "health_window_hours": 24.0,
    "health_min_calls": 5,
    "health_error_rate_threshold": 0.95,
    "review_risk_penalty": 0.5
  },
  "toolgraph": {
    "enabled": false,
    "source": "stdio",
    "bundle_path": "~/.memtomem/toolgraph/policy-bundle.json",
    "command": "toolgraph",
    "args": ["serve"],
    "env": null,
    "agent_id": "stm-proxy",
    "server_name_map": {},
    "query_profile": "strict",
    "on_unreachable": "open",
    "on_agent_not_found": "fail_start",
    "on_protocol_error": "fail_start",
    "on_tool_not_found": "open",
    "risk_penalty_scale": 1.0,
    "timeout_seconds": 5.0,
    "consult_cache_enabled": true,
    "consult_cache_path": "~/.memtomem/toolgraph_consult.db",
    "consult_cache_max_scopes": 64
  }
}
```

`max_upstream_bytes` is the fail-closed inbound boundary for the complete MCP
result envelope, including text, images, `structuredContent`, result `_meta`,
and error payloads. The default is 40 MiB. It is distinct from
`max_upstream_chars`: the character limit shapes text before compression,
whereas the byte limit rejects the whole oversized result before it can enter
the cache, compression, indexing, or surfacing pipeline.

The cap is measured on each decoded message's compact JSON size, where the
transport hands it to the client session. Insignificant whitespace an upstream
sent is not counted, and neither are the defaults validation fills in further
along: a validated result can serialize larger than the envelope that carried
it, because a content block's omitted `type` discriminator is added per block.
The envelope is the boundary the proxy enforces; the parsed result's size is a
different number and is not.

The limit applies to every inbound message, and what happens next depends on
who is waiting for it. An oversized result fails only the one call it belongs
to. An oversized server-to-client request — a reverse RPC such as sampling,
roots, or elicitation — is answered with an `Invalid Request` error carrying
the same id, so the upstream handler that sent it is not left waiting. An
oversized notification is dropped with a warning, because nothing is waiting
on it.

The `auto_index` and `extraction` keys are reserved and unsupported by the
bundled mms server. They remain accepted for compatibility and are meaningful
only to custom embedders that construct `ProxyManager` with an `index_engine`.

The per-upstream timeout fields form a three-part contract:

- **Connect/discovery deadline** — `connect_timeout_seconds` is one end-to-end
  budget covering transport entry (process spawn or HTTP/SSE connect), MCP
  `initialize()`, and the `tools/list` discovery call; each phase gets whatever
  remains, so a slow phase never grants later phases a fresh window. It applies
  identically at first connect and at every reconnect. For `sse` /
  `streamable_http` the same value is also passed to the SDK client factory as
  its `timeout=` (the HTTP connect budget); the stream read timeout
  (`sse_read_timeout`) stays at the SDK default so long-lived streams don't
  inherit the connect budget.
- **Per-attempt tool-call timeout** — `call_timeout_seconds` bounds each
  `tools/call` attempt; a timed-out attempt is cancelled, the session is
  reconnected, and the retry loop proceeds (subject to the replay-safety gate).
- **Overall call deadline** — `overall_deadline_seconds` caps the total
  wall-clock across all attempts of one call: each attempt's effective timeout
  is `min(call_timeout_seconds, remaining deadline)`.

All three must be finite positive numbers, as must `lock_timeout_seconds`,
`llm_timeout_seconds` ([LLM Compression](compression.md#llm-compression)),
`toolgraph.timeout_seconds` and `relevance_scorer.embedding_timeout` (the
embedding HTTP timeout). The retry backoff fields `reconnect_delay_seconds`
and `max_reconnect_delay_seconds` (zero allowed) and `circuit_reset_seconds`
(below) must be finite too (#1602): the call's remaining
`overall_deadline_seconds` already bounds each backoff sleep, so a cap at or
above both it and `reconnect_delay_seconds` leaves the backoff uncapped in
effect, and `max_retries: 0` turns retries off. The proxy file loader
rejects `Infinity` (which `json.loads` reads) in one of them after applying
`MEMTOMEM_STM_PROXY__*` overrides; `mms config validate` checks the file as
written (#1560).

`circuit_max_failures` / `circuit_reset_seconds` configure the per-upstream
circuit breaker (#608). The breaker counts **one failure per call** that
exhausts its retry/deadline budget on a transport fault or timeout — not one
per attempt. Any completed round-trip *closes* the breaker instead — a
tool-level `isError` result and a JSON-RPC protocol error both prove the
upstream replied, so both reset the failure streak. After
`circuit_max_failures` consecutive failed calls the breaker opens: further
calls to that upstream fast-fail with a `circuit_open` error instead of
paying the full retry/deadline cost, while cached responses keep serving and
other upstreams are unaffected. After `circuit_reset_seconds` the next call
goes through as a probe — success closes the breaker, failure re-opens it.
Set `circuit_max_failures: 0` to disable the breaker for that upstream. For a
breaker that, once open, practically never probes on a timer, use a large
finite `circuit_reset_seconds` such as `1e9` (about 31 years); `Infinity` is
refused (#1602).
Per-upstream breaker state is visible in `stm_admin(action="proxy_health")`. Unlike
`max_retries` and the timeout knobs (read per call from the hot-reloaded
config), the `circuit_*` thresholds are baked into the breaker at connect
time: edits apply on the next restart, not via hot-reload.

`selection_telemetry` (off by default) appends one `selection` + one
`execution` JSONL record per proxied call — which tool the client picked out
of the advertised candidate set, and how the call went. The schema, the
redaction policy (no raw arguments, results, or error text ever reach the
log), and the replay-join contract are documented in
[selection-telemetry.md](selection-telemetry.md). The flag is read at
startup, like `metrics.enabled` — toggling it requires a restart.

`tool_relevance` ranks the advertised tools against each call's query signal
(deterministic BM25) and records the result into the selection event's
`candidate_features` — telemetry input only, exposure never changes. It is
inert unless `selection_telemetry` is enabled, hot-reloadable, and bounded
by `top_n`. `ranker` names the implementation (`bm25`, the only one today);
because it is read per call, switching back is a config edit unless the
environment sets `ranker` (`MEMTOMEM_STM_PROXY__TOOL_RELEVANCE__RANKER`, or
the `MEMTOMEM_STM_PROXY` / `MEMTOMEM_STM_PROXY__TOOL_RELEVANCE` JSON blocks),
which overrides the file. Details in
[selection-telemetry.md](selection-telemetry.md).

`exposure` configures the tool-exposure hard filter: at advertisement time
the proxy rejects tools that are config-hidden, scoped out of the active
profile via `expose_in_profiles` (per-upstream or per-tool — tool wins),
structurally broken (composed name over the 64-char MCP limit, duplicate
composed names), or — under the `strict` profile — flagged by a signal:
credential-looking text in the tool's description/schema, or a
consistently-failing recent history in `proxy_metrics.db`
(`health_error_rate_threshold` over `health_min_calls`+ calls within
`health_window_hours`; only upstream-attributable errors count). Under
`review`, signal-flagged tools stay advertised but carry
`review_risk_penalty` in tool-relevance telemetry; under `explore`, signal
rules are off. Health is evaluated once at startup, so a tool does not slide
in and out of the advertisement as calls fail — a health-hidden tool is
re-evaluated at the next restart and returns once its failures age out of the
window. What the *upstream* declares is re-read when it changes: a reconnect
or a `tools/list_changed` re-runs the filter, reconciles what is registered,
and, when that changed the registry, asks clients to re-list (#917) —
reaching those on the 2026-07-28 revision with a `subscriptions/listen`
stream; a legacy client keeps its list, but can no longer call a tool the
reconcile withdrew. Reject
reasons land in each selection event's `reject_reasons` when
`selection_telemetry` is enabled; see
[selection-telemetry.md](selection-telemetry.md) for the reason vocabulary.

`toolgraph` (off by default) plugs an **optional external tool-graph
eligibility provider** into that same hard filter as an additional rule
source. The default `source: "stdio"` consults a separate, non-proxied
tool-graph MCP server once at startup (default command `toolgraph serve`) for
cross-server authorization / data-flow eligibility facts, and feeds its
per-candidate verdicts into `filter_tools` alongside the native rules. The
graph is *consulted, never proxied* — its tools never reach the client and STM
holds no Python-level dependency on it. Per-candidate rejects follow the
exposure profile ladder (strict rejects / review demotes / explore ignores)
under `toolgraph_*` reason codes; ranking can never resurrect them.

```json
{
  "toolgraph": {
    "enabled": true,
    "command": "toolgraph",
    "args": ["serve"],
    "agent_id": "stm-proxy",
    "server_name_map": { "docs-langchain": "langchain-docs" },
    "query_profile": "strict",
    "on_unreachable": "open",
    "on_agent_not_found": "fail_start",
    "on_protocol_error": "fail_start",
    "on_tool_not_found": "open",
    "risk_penalty_scale": 1.0,
    "timeout_seconds": 5.0,
    "consult_cache_enabled": true,
    "consult_cache_path": "~/.memtomem/toolgraph_consult.db"
  }
}
```

For the recommended local gateway workflow, publish a portable bundle and let
STM enforce it without keeping Toolgraph or its graph database in the request
path:

```bash
toolgraph policy compile --agent stm-proxy --profile review \
  --output ~/.memtomem/toolgraph/policy-bundle.json
mms gateway mode review --apply
mms gateway status
mms gateway explain github::create_issue
```

This sets `source: "bundle"`. STM computes and reports the exact byte digest,
and validates the schema, agent/profile scope, graph instance/generation, and
each live MCP tool contract fingerprint before atomically adopting the
snapshot. A changed bundle is checked whenever the proxy manager rebuilds its
filtered catalog and before each proxied call; the call gate runs before
response-cache lookup. The external MCP tool list is registered at startup and rebuilt when an
upstream replaces its own catalogue (#917), so a running session blocks a
newly denied call immediately, while a bundle change alone refreshes
client-visible tool presence only after STM/the client restarts. In `strict`,
rejected, missing, drifted, or invalid policy fails closed. In `review`, the
same decision is observable as would-block while the call remains available.
`explore` leaves signal-based
policy non-enforcing. Bundle mode never starts a Toolgraph subprocess and the
`on_*` stdio failure knobs do not apply.

Use `review` first for a vibe-coding-friendly rollout, inspect decisions with
`mms gateway explain`, then switch to `strict` after the catalog and grants are
stable. Both inspection commands take `--json`; their failure codes are listed
under the `--json` contract in [cli.md](cli.md#mms--memtomem-stm-proxy). `mms gateway mode` previews by default; only `--apply` writes the
configuration. After `--apply` it reads the configuration the way the server
starts: it warns when `MEMTOMEM_STM_*` values override what it wrote, and when
a `strict` bundle configuration would stop the server from starting because it
finds no usable file at the bundle path or the two profiles differ (with the
proxy disabled, once it is enabled). The answer is for the selected config file
with the command's own environment and working directory, not an MCP client
registration's `env` block. See the
[gateway CLI reference](reference/cli-gateway.md#toolgraph-policy-gateway).

With `source: "stdio"`, enabling the block makes the graph's backend a startup
prerequisite. The four `on_*` knobs choose the posture when the consult
cannot produce a usable verdict:

- **`on_unreachable`** (`open` default) — the graph server is down, the consult
  times out, or a compatible Toolgraph server returns its typed
  `backend_unavailable` MCP envelope. `open` degrades to STM-native rules;
  `closed` withholds every tool (high-assurance).
- **`on_agent_not_found`** (`fail_start` default) — `agent_id` is unknown to
  the graph, almost always a typo. `fail_start` refuses startup loudly so a
  typo cannot silently disable enforcement; `open` / `closed` are explicit
  opt-ins.
- **`on_protocol_error`** (`fail_start` default) — the graph is reachable but
  returns an incompatible, untyped, unknown, or malformed error response.
  Legacy Toolgraph versions do not declare backend availability separately,
  so their backend failures still surface here and fail startup by default.
  STM never classifies errors by matching message text. Toolgraph agent,
  profile, candidate, and verdict refs are exact-match identifiers: if one
  contains a lone surrogate that cannot encode to UTF-8, STM treats it as a
  protocol error under this knob. It never escapes or rewrites the identifier,
  and validates it before both cold and cached consult paths. The response
  check is deliberately whole-payload: every identity-bearing field is
  validated, including ones this STM version does not itself read (`eligible`,
  `tool_key`). An unencodable identifier anywhere in the verdict is evidence
  the provider is emitting identities STM cannot round-trip, and a field that
  is unread today becomes load-bearing on the next schema. Under this knob's
  `fail_start` default that refuses startup — set it to `open` or `closed` if
  you would rather degrade than block on a provider you do not control.
- **`on_tool_not_found`** (`open` default) — a specific candidate was never
  crawled (the graph's blind spot). `open` keeps the working tool advertised;
  `closed` rejects uncrawled candidates.

A failure that resolves to `open` SKIPS the external rule family for the
session — so it is surfaced loudly: a startup WARNING and a `DEGRADED` line in
`stm_admin(action="proxy_health")`, so a one-time `open` cannot silently become a permanent
enforcement blind spot. The `proxy_health` action also reports a `WITHHOLDING ALL`
posture (a `closed` knob fired) and, on success, the active graph generation,
the count of graph-rejected tools, the count carrying a graph risk penalty, and
the count with a recorded `rank_features` row (which distinguishes an
enrichment that ran and found everything clean from one that never ran).

The startup eligibility verdict is disk-cached when `consult_cache_enabled`
(default `true`) at `consult_cache_path` (default
`~/.memtomem/toolgraph_consult.db`). A restart reuses the prior session's
`eligible_tools`/`rank_features` evaluation only when the graph's
`graph_generation` — plus the candidate ref-set, agent, profile, and backend
fingerprint — all match a cached row; a ref-set or `server_name_map` change
invalidates the hit. The backend fingerprint covers `command`, `args` and the
env *names* (never values), and is an HMAC under a random key kept in
`<consult_cache_path>.key` beside the database, so a copy of the database
cannot confirm a guessed command line. Deleting that key file empties the
consult cache on the next start; an unreadable one makes STM consult without
the disk cache for that run. Purged rows can stay readable in the file's free
pages; deleting `toolgraph_consult.db` while STM is stopped removes them, provided
no other store shares that file (a shared file loses that store's data too). A cheap `eligible_tools([])` generation probe still runs
on every start, so a degraded, unreachable, or rolled-back graph is always
re-detected (the `on_*` knobs and `DEGRADED` health line stay loud) and is
never masked by a stale cache hit. Only an agent-found full consult is written.
Set `consult_cache_enabled` to `false` to force a full consult each start.

- **`risk_penalty_scale`** (`1.0` default) — beyond the hard *reject* verdict,
  the graph assigns each *eligible* candidate a rule-based `risk_score`
  (`[0,1]`: e.g. an authorized tool whose evidence chain has unbacked edges).
  STM maps it to a tool-relevance `risk_penalty = min(risk_score * scale, 1.0)`
  that **demotes** the eligible-but-risky tool in ranking telemetry (#466) — in
  every profile, since this is a ranking signal, not an exposure one (ranking
  can neither resurrect nor hard-reject). When `> 0` the consult runs a second,
  best-effort `rank_features` batch query in the same startup session; if that
  query fails the proxy advertises normally and ranks without graph penalties
  (logged, never a startup gate). The penalty composes with the native
  `review_risk_penalty` (review profile) via a complement-product, and a
  graph-derived penalty stamps the `v3-bm25-graph-risk-penalty` ranker cohort
  (see [Selection telemetry](selection-telemetry.md)). `0` disables the
  *penalty*; the `rank_features` query itself still runs when
  `selection_telemetry.enabled` is set, because the same response carries the
  per-candidate `graph_facts` that telemetry records. With both off, the
  enrichment is skipped entirely.

`server_name_map` translates an STM upstream connection key to the
tool-graph's *crawled* server name. In the example, `docs-langchain` is the key
under STM's `upstream_servers`, while `langchain-docs` is the name recorded
when toolgraph crawled that server. STM consults candidate references as
`<graph-crawled-name>::<raw-tool-name>`.

Crawl the proxy's **upstream servers directly**, using their raw tool names.
Do not crawl `memtomem-stm` itself: that records the proxy server name and
prefixed names such as `langchain__search_docs`, which do not match the
upstream references STM sends to toolgraph. If the STM connection key differs
from the name used during the crawl, add the translation to `server_name_map`;
an empty map assumes identity.

If every candidate from an upstream comes back as `TOOL_NOT_FOUND`, check crawl
coverage and `server_name_map` before treating the result as a governance
denial. `stm_admin(action="proxy_health")` confirms that the provider is active and shows the
graph generation and aggregate enforced rejects; the startup warning `All N
tool(s) from upstream ... are unknown to the tool-graph` identifies the
specific unmapped upstream. Under the default `on_tool_not_found: "open"`,
unresolved candidates remain advertised. The provider runs only when
`enabled` — a disabled block is fully inert.

### Token-equivalent budgets (CJK / non-Latin workloads)

By default, every result-size budget in STM is expressed in **characters** (`max_result_chars`, `default_max_result_chars`, `head_chars`). For Latin-script content this approximates token spend reasonably — English averages ~4 characters per token in modern BPE tokenizers (GPT-3.5/4 cl100k_base, similar for Claude). For Korean, Chinese, and Japanese content it does not: Korean averages ~1.85 chars/token, so the same character budget caps roughly **half** the token spend the operator probably intended, and char-based compression gates trip on Korean responses that are token-dense but character-light.

Three opt-in fields make budgets token-aware without breaking existing char-based configs:

- **`chars_per_token`** — chars-per-token ratio used to convert a token budget to a char budget. Configurable at `ProxyConfig` (default `3.5`), per upstream server, or per tool. Lower it for non-Latin content (`~2.0` for Korean, `~1.3` for Chinese). Cascading resolution: tool override → server → proxy default, resolved independently of where the token budget comes from — a tool that states only its ratio still converts the budget it inherits from the server. A per-tool `max_result_chars` with no per-tool `max_result_tokens` beside it ends the question first: a char budget is absolute, so no ratio applies under it. The value must be **finite** at every level — a JSON `Infinity` is rejected when the config loads, rather than accepted and then failing, at conversion time, every call whose budget it would have converted. When a token budget converts to less than one character, the resolved budget is one character, never zero; the separate model-scaled budget below answers the same situation by falling back to `default_max_result_chars` instead, since a degenerate model budget means "scaling off" rather than "no output".
- **`max_result_tokens`** — token-equivalent budget on `UpstreamServerConfig` and `ToolOverrideConfig`. When set, takes precedence over `max_result_chars` and is converted to a char budget at gate time via the resolved `chars_per_token`. Bounded above by the largest signed-64-bit integer, so the token budget and the char budget it converts to share one domain — an unbounded value would break the response-cache fingerprint rather than the conversion.
- **`token_estimation_mode`** — `static` (default) keeps the conversion above. `unicode` estimates the actual response at runtime, passes through responses that fit the token budget, and derives a response-specific character budget when they do not. Resolution is tool → server → proxy. Tools on the zero-loss `progressive` strategy are unaffected under the default legacy delivery: chunked delivery has no result-size gate, so their budgets and metrics keep the static behavior. Under `delivery_format: "structured"` the Unicode estimate applies to them too, because the initial structured frame and its continuations share one budget (see [Structured chunk delivery](compression.md#structured-chunk-delivery)).

Example — a Korean-content upstream (e.g. a Korean documentation MCP server):

```json
{
  "upstream_servers": {
    "ko_docs": {
      "command": "...",
      "prefix": "kr",
      "max_result_tokens": 1500,
      "chars_per_token": 1.85,
      "token_estimation_mode": "unicode",
      "tool_overrides": {
        "summarize": {
          "max_result_tokens": 500
        }
      }
    }
  }
}
```

In `static` mode the default tool gets a `1500 × 1.85 = 2775` char budget and
`summarize` gets `500 × 1.85 = 925`. In `unicode` mode STM first estimates the
actual response tokens. A fitting response stays on the no-op path; an
oversized response receives a proportional character budget before the
existing retention floor and compressor run. The estimator is calibrated
against `cl100k_base` on a paired EN/KO corpus, but remains an approximation,
not a provider billing count.

Separately, set `advertise_context_query=true` at proxy level to add the
optional proxy-only `_context_query` string to advertised upstream tool schemas.
It is disabled by default, never overwrites an upstream property of the same
name, and is stripped before the call is forwarded.

#### Token budgets bound spend, not information

A token budget caps context spend, not information throughput. Korean content encodes the same information in roughly **1.57× more tokens** than English at `cl100k_base` (PR-attached corpus measurement: 19,084 EN tokens vs 30,009 KO tokens for the same 13 doc pairs). So setting the same `max_result_tokens` on an EN upstream and a KO upstream:

- bounds context spend equally (both gate at the chosen token count), and
- delivers **less information** to the KO consumer (≈64% of EN-equivalent information at the same token target).

If your goal is equal information throughput rather than equal spend, scale KO budgets ~1.5× upward (and CJK-ideograph budgets accordingly).

#### Bootstrap shortcut: `mms init --lang ko`

For first-time setup of a Korean-content STM proxy, `mms init` accepts a `--lang` flag that writes the calibrated KO preset directly so you don't need to transcribe the numeric fields above:

```bash
mms init --lang ko
```

This writes:

- **Proxy-level**: `chars_per_token=1.85`, `default_max_result_chars=8500`
- **Per-imported-server**: `max_result_tokens=2000`, `chars_per_token=1.85`

Equivalent JSON (what ends up in `~/.memtomem/stm_proxy.json`). The server key (`<your-server-name>` below) and `prefix` come from whatever `mms init` discovered or you typed in the manual flow — `--lang ko` only adds the four token-aware fields, never invents server names:

```json
{
  "enabled": true,
  "chars_per_token": 1.85,
  "default_max_result_chars": 8500,
  "upstream_servers": {
    "<your-server-name>": {
      "prefix": "<your-prefix>",
      "command": "...",
      "max_result_tokens": 2000,
      "chars_per_token": 1.85
    }
  }
}
```

Without `--lang`, an interactive prompt fires on a TTY (questionary select; falls back to `click` Choice prompt under `MMS_NO_TUI=1`). Non-TTY callers without `--lang` get EN (no preset) silently — `--lang ko` is the scriptable opt-in. `--lang en` is supported for explicit "no preset" intent and writes nothing language-specific.

Only EN and KO are shipped: KO is the only language with empirical calibration in PR #274's measurement corpus. ZH/JA are intentionally omitted until analogous calibration lands.

### Upstream prefix invariants

Each `upstream_servers.<key>.prefix` must be **non-empty** and **unique across all upstreams** — both are enforced at config load and raise `ValidationError` on violation:

- Empty or whitespace-only prefix produces composed tool names like `__list_items` and skews the 64-char overflow guard. (#266)
- Two upstreams sharing a prefix collide on `<prefix>__<tool>` and used to silently drop the second-loaded duplicate at startup with only a `logger.warning`. The validator now names every offending upstream key in one error so the typo surfaces at config load. (#265)

Hot-reload (`ProxyConfigLoader`) keeps the previously cached config when a reloaded edit fails validation, so a running proxy stays serving its last known-good upstreams instead of going dark on a typo.

### Hot-reload

The config file is **hot-reloaded** — changes take effect on the next tool call without restarting STM. Adding or removing upstream servers still requires a server restart because transport connections are established once at startup.

| Setting group | Hot-reload? | Notes |
|---------------|-------------|-------|
| Per-server compression, cleaning, response-path `tool_overrides` | Yes | `compression`, `delivery_format`, `max_result_chars`, `retention_floor`, `cleaning.*`, and the per-tool budget/cache/compression fields take effect on the next tool call — for how a **response** is compressed. The `tool_overrides` fields that shape what is **advertised** instead (`description_override`, `hidden`, `expose_in_profiles`, and the `compression`/`hybrid` values that decide the convention suffix) are covered by the row below, not this one. |
| Per-server retry/timeout/cache knobs | Yes | `max_retries`, `call_timeout_seconds`, `overall_deadline_seconds`, `reconnect_delay_seconds`, `max_reconnect_delay_seconds`, `cache`, `cache_ttl_seconds` are read per call |
| Connection-affecting fields (`transport`, `url`, `headers`, `command`, `args`, `env`; `connect_timeout_seconds` on `sse`/`streamable_http`) | Yes (live reconnect) | Applied on the next call that misses the requested connection identity's cache: a connection edit isolates prior entries, and the replacement connection is prepared first, then swapped in. If it can't connect, the old connection keeps serving without caching its replies under the new identity, and the failed edit isn't retried until the config changes again. |
| `relevance_scorer.*` | Yes | All seven fields (`scorer`, `embedding_provider`, `embedding_model`, `embedding_base_url`, `embedding_timeout`, `embedding_cache_size`, `privacy_scan_enabled`). A change in any field rebuilds the scorer instance in place, which discards the embedding cache with it. A rebuild into `scorer: embedding` with `privacy_scan_enabled: false` and a non-loopback `embedding_base_url` logs the same WARNING as startup. SELECTIVE and HYBRID build their compressor per call, so a scorer edit reaches the next SELECTIVE/HYBRID call too. |
| `llm.*` compressor config | Yes | Changing any field closes the old `LLMCompressor` and constructs a new one lazily on the next tool call. |
| Per-server `prefix` | **No** (restart) | Part of the tool names registered with the client; only an upstream catalogue change re-derives the advertisement (#917), and a `prefix` edit is not one. |
| Anything shaping **advertised tool metadata** (`max_description_chars`, `host_description_cap`, `description_override`, `recover_upstream_description`, suffix-driving `compression`/`hybrid`, `strip_schema_descriptions`, `advertise_context_query`, `hidden`, `expose_in_profiles`, `exposure.profile`) | **No** (next registration) | Applied where a tool is advertised, so an edit reaches a client only when the advertisement is rebuilt — a restart or an upstream catalogue change. Global values (`max_description_chars`, `host_description_cap`, `strip_schema_descriptions`, `advertise_context_query`, `recover_upstream_description`, `exposure.profile`) are read live but still only at that rebuild, as are the suffix-driving `compression`/`hybrid` values at every level — the suffix predicts what a **call** will do, and calls read those live, so a rebuild resolves them the same way (#924). The remaining per-server and per-tool values (`description_override`, `hidden`, `expose_in_profiles`, per-server `max_description_chars`, `strip_schema_descriptions`) come from the connect-time snapshot, so they need a reconnect on top of the rebuild. `exposure.health_window_hours`, `health_min_calls`, and `health_error_rate_threshold` are **restart-bound**: the health flags they produce are computed once at startup and reused by every later rebuild. Description limits compose as `min(server, global, host_description_cap)` with the host term omitted when unset and `strip_schema_descriptions` as `server or global`, neither as an override — see [Advertised tool descriptions](reference/proxy-config.md#advertised-tool-descriptions). |
| Toolgraph bundle decisions | Calls: **Yes**; advertised list: only on an upstream catalogue change | A changed strict denial gates the next call before cache/upstream access. A live edit of `toolgraph.agent_id`, `query_profile`, `bundle_path`, `server_name_map` or `exposure.profile` is checked or rebound at the next call too, with the bundle file unchanged (#1586). A `risk_penalty_scale` edit updates the penalty map when the next call or advertisement build binds a snapshot (not while `strict` is rejecting the bundle); relevance ranking uses the penalties captured at the advertisement build. The advertised list is rebuilt when an upstream replaces its catalogue (#917); otherwise restart STM/the MCP client. |
| Per-server `circuit_*` breaker thresholds | **No** (restart) | The breaker is built at connect time on the connection object (#608). |
| Adding / removing upstream servers | **No** (restart) | Transport connections are established once at startup. |

Omitting `embedding_base_url` (or setting it to `null`) lets provider-aware defaults fill it in — `ollama → http://localhost:11434`, `openai → https://api.openai.com`.

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant CLI as mms
    participant File as stm_proxy.json
    participant Watcher as ConfigWatcher
    participant STM as proxy runtime
    actor Agent

    User->>CLI: mms add github --prefix gh ...
    CLI->>File: write new server entry
    Watcher-)Watcher: detect mtime change
    Watcher->>STM: reload()
    Note over STM: new ToolConfig built;<br/>existing in-flight call unaffected
    Agent->>STM: next proxied call
    STM-->>Agent: served with new config
```

## Transport Types

| Transport | Config fields | Description |
|-----------|---------------|-------------|
| `stdio` (default) | `command`, `args`, `env` | Standard subprocess MCP server |
| `sse` | `url`, `headers` | Server-Sent Events over HTTP |
| `streamable_http` | `url`, `headers` | HTTP streamable responses |

`headers` values (e.g. `Authorization`) are stored in the config file in plaintext — the file is chmod `0600` best-effort, but treat it as secret-bearing. CLI `--json` surfaces (`mms list` / `status` / `add`) mask the values, keys preserved. Register headers with `mms add --header KEY=VALUE` (repeatable).


### Explicit server character budgets

An omitted server `max_result_chars` inherits the model-aware global budget.
An explicit value, including `8000`, takes precedence over that global value.
Tool character overrides and token-budget precedence still apply; the retention
floor can raise the resulting budget to preserve content.

Because the field's presence is what carries that distinction, the CLI writes it
only when you state one: `mms add` emits `max_result_chars` only with
`--max-chars`, and the entries generated by `mms init` (imported, demo, and
manually entered) and by `mms project` registry import omit it at server level.
The demo entry states one in a tool override, for the bundled issue thread
alone.

**Existing configurations are not rewritten.** A config generated by an earlier
version carries a literal `"max_result_chars": 8000` that those versions then
ignored, resolving to the global budget instead — commonly the 16,000-character
`default_max_result_chars`. Read by this version, that same literal is a stated
budget and resolves to 8,000. Delete the field to restore inheritance, or set the
value you want.

That applies only where the literal is the budget actually in force. An entry
that also carries a token budget is unaffected: `mms init --lang ko`, for
instance, writes `max_result_tokens: 2000` and `chars_per_token: 1.85` beside it,
and a token budget outranks a character one at the same level — such a server
resolved to 3,700 characters before and still does.
