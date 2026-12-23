# memtomem-stm

[Official website](https://memtomem.com/stm/) · [한국어](https://memtomem.com/ko/stm/) · [Interactive demo](https://memtomem.com/stm/#preview) · [Documentation](https://memtomem.com/stm/overview/)

[![PyPI](https://img.shields.io/pypi/v/memtomem-stm)](https://pypi.org/project/memtomem-stm/)
[![Python versions](https://img.shields.io/pypi/pyversions/memtomem-stm)](https://pypi.org/project/memtomem-stm/)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue)](https://github.com/memtomem/memtomem-stm/blob/main/LICENSE)
[![CLA](https://img.shields.io/badge/CLA-required-green)](https://github.com/memtomem/memtomem-stm/blob/main/CLA.md)

> 🧪 **Beta** — the core proxy path (compression, caching, surfacing) is ready for everyday use. APIs and defaults may still change between 0.x minor releases, always with an Upgrade notes entry, and a few features are marked [experimental](https://github.com/memtomem/memtomem-stm/blob/main/README.md#feature-maturity). Feedback and issue reports are especially welcome: [Issues](https://github.com/memtomem/memtomem-stm/issues) · [Discussions](https://github.com/memtomem/memtomem-stm/discussions).

One local MCP proxy that compresses tool responses, caches repeated calls, and
adds relevant memory from your own memtomem server.

memtomem-stm sits between your MCP client and the MCP servers you register
with it. Each client starts its own STM process over stdio and calls those
servers' tools through it; servers the client still connects to directly
bypass STM. STM can shrink a response, answer a repeat from its cache instead
of calling the upstream again, and add memories from a memtomem LTM server you
configure — without changes to upstream code.

It only sees calls routed through it over MCP. Your client's built-in tools
(file reads, shell, web fetch) bypass it; the optional `mms hook` covers part
of that path, described in
[What STM proxies](https://github.com/memtomem/memtomem-stm/blob/main/README.md#what-stm-proxies--and-what-it-doesnt).

**What memtomem-stm does:**
- **Compresses large responses** — reduces long tool output toward a
  configurable budget, and can split it into pages the agent reads on demand.
  [Compression](https://github.com/memtomem/memtomem-stm/blob/main/docs/compression.md)
- **Caches repeated calls** — can answer a matching repeat from a local SQLite
  cache instead of calling the upstream again. The configured cache policy
  decides which tools are eligible, and a response split into pages is not
  cached.
  [Caching](https://github.com/memtomem/memtomem-stm/blob/main/docs/caching.md)
- **Adds memory next to the response** — with a memtomem LTM server
  configured, can add relevant memories from it to tool responses, cache hits
  included. The memories come from that server.
  [Surfacing](https://github.com/memtomem/memtomem-stm/blob/main/docs/surfacing.md)

<p align="center">
  <img src="https://raw.githubusercontent.com/memtomem/memtomem-stm/main/docs/assets/architecture.svg" width="480" alt="Your agent, such as Claude Code, Cursor, or Claude Desktop, talks MCP to memtomem-stm, which passes tool responses through CLEAN, COMPRESS, then SURFACE. STM forwards tool calls over MCP (stdio, SSE, or HTTP) to upstream servers such as filesystem, github, or any other MCP server. When a memtomem LTM server is configured, SURFACE reads relevant memories from it, also over MCP.">
</p>

## Try a long MCP response

After installing STM, run the local issue-thread comparison:

```bash
mms try
```

```text
Trial settings: selective compression with a configured budget of 2,000 characters
Direct MCP: 10,036 text characters
STM: 1,494 text characters including follow-up responses
Follow-up calls: 1
Ship the SQLite cache with a one-hour TTL. The replay returned identical results on all 120 read-only requests.
In a separate run, STM added this bundled example memory to the issue response:
Earlier decision: cache TTLs above one hour served stale issue data in the March incident, so one hour is the ceiling.
```

These are measured text lengths for the bundled example, with memory surfacing
off. STM retrieves the decision from the thread and checks its evidence. The
`Trial settings` line names the settings the trial reads the thread under. A
server you add gets `auto` compression with a configured budget of 16,000
characters unless your config sets another; the bundled thread fits that
budget, so under those defaults STM does not compress it. The
last two lines come from a second read with surfacing on, against a bundled
stand-in that returns one fixed memory; with your own
[memtomem LTM server](https://github.com/memtomem/memtomem-stm/blob/main/docs/surfacing.md)
the memories are the ones it retrieves. The trial uses a temporary
directory and runs offline with your client closed. To try a server you already
use, run `mms add --import` and select one server. The importer prints the
client prompt, verification step and undo command. For a stdio definition
stored only in Codex TOML, follow the
[Codex registry and project routing guide](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/project-scoped-mcps.md).

## Installation

Python **3.12 and 3.13** are supported. Python **3.14 is experimental** and
tested in Ubuntu CI; use 3.12 or 3.13 for a supported runtime.

```bash
pip install memtomem-stm
```

Or with [uv](https://docs.astral.sh/uv/):

```bash
uv tool install memtomem-stm     # install mms / memtomem-stm as global CLI tools
uvx memtomem-stm --help          # or run without installing
uv pip install memtomem-stm      # or install into the active environment
```

memtomem-stm is **independent**: it has no Python-level dependency on memtomem core. To enable proactive memory surfacing, point STM at a running memtomem MCP server (or any compatible MCP server) — communication happens entirely through the MCP protocol.

| Connected LTM capability | STM behavior |
| --- | --- |
| No core | Proxying, compression, and caching remain available; LTM surfacing is disabled |
| No `context_compose` advertisement, or schema 0/1 | Legacy `mem_search` surfacing |
| `context_compose` schema 2 | Optional scoped Pinned Context composition |
| `context_compose` schema 3 | Pinned composition plus adjacent context-window chunks |
| `context_compose` schema 4+ | Schema 3 behavior plus score-scale and reranker metadata |
| `candidate_propose` schema 1+ | Optional review-first proposal submission |

Core 0.3.8 is the tested legacy baseline, 0.3.9 first advertises schema 2,
Core 0.3.10 first advertises schema 3, and Core 0.3.12 first advertises schema
4. Runtime behavior always follows the connected server's advertised
capability, not its package version. The released-Core compatibility smoke also
covers Core 0.3.13, 0.3.14, 0.4.0, 0.5.0 and the current Core 0.6.5 release.

## Upgrade

Read the target release's [Upgrade notes](https://github.com/memtomem/memtomem-stm/blob/main/CHANGELOG.md)
before upgrading. When a note says the daemon protocol changes, quit the MCP
hosts and run `mms daemon stop` with the old build **first**: the new build
cannot reach a daemon the old one started. The full sequence is in
[Upgrading](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/operations.md#upgrading).

```bash
uv tool upgrade memtomem-stm                 # uv tool installation
python -m pip install --upgrade memtomem-stm # virtualenv / pip installation
mms version
mms doctor
```

Client registration is kept unchanged by default; use
`mms register --replace-registration` only when you intentionally want to
refresh it.

## Quick Start

All three installed commands—`mms`, `memtomem-stm`, and
`memtomem-stm-proxy`—resolve to the same CLI and MCP server entrypoint. The
shortest first-success path is:

```bash
mms init --demo --client auto  # no-network read-only first-success path
mms doctor    # exit 0 (WARNs allowed) means the proxy setup is usable
```

Restart the selected client and ask it to call `demo__demo_search`, for example
with `{"topic": "cache"}`. A client may display the same MCP wire tool as
`mcp__memtomem-stm__demo__demo_search`; `demo__demo_search` is the alias STM
advertises, while the leading `mcp__<client-server>__` portion is added only by
some client UIs.

Then ask it for the issue thread `mms try` reads:

```text
Use the demo__demo_issue_thread tool: what was the final decision?
```

STM returns a table of contents in place of the 10,036-character thread, and
the client is expected to follow up with `stm_proxy_select_chunks` for the
`Final decision` section. `mms stats --week --source mcp` records the call and
its follow-up; the
[Getting Started guide](https://github.com/memtomem/memtomem-stm/blob/main/docs/getting-started.md#5-call-a-proxied-tool)
has the line to expect.

The filesystem path is separate from the bundled demo. Register it before
asking for `fs__read_file`:

```bash
mms add filesystem \
  --command npx \
  --args "-y @modelcontextprotocol/server-filesystem /home/user/projects" \
  --prefix fs
mms register
mms doctor
```

Your client should now list `fs__read_file` (possibly displayed with a client
prefix as `mcp__memtomem-stm__fs__read_file`). An LTM warning is expected when
no memtomem server is configured; it disables memory surfacing only, not
proxying, compression, caching, or Claude Code/Codex's own client-managed
memory.

Continue with the complete
[Getting Started guide](https://github.com/memtomem/memtomem-stm/blob/main/docs/getting-started.md),
including manual client registration, imports, verification, and next steps.
Korean-speaking Claude Code and Codex CLI users can follow the
[한국어 바이브코딩 시작 가이드](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/vibe-coding-getting-started-ko.md).

## What STM proxies — and what it doesn't

STM is an MCP proxy: it sees a tool call only if the client routes that call through the MCP protocol. Coverage depends on **how your client invokes the tool**, not on what the tool does.

**STM sees:** any MCP server you register with `mms add` — STM advertises each
tool on the MCP wire as `<prefix>__<tool>`, while some clients display it as
`mcp__<client-server>__<prefix>__<tool>` — plus LTM surfacing calls to a
configured memtomem server.

**STM does NOT see through the MCP proxy path:**
- **Claude Code's built-in tools** — `Read`, `Write`, `Edit`, `Bash`, `Grep`, `Glob`, `WebFetch`. They run inside the client and never reach an MCP server, so their token spend is invisible to STM and unaffected by compression or caching.
- **Cursor / Windsurf / Claude Desktop built-ins** — same principle: anything the client provides natively bypasses the MCP layer.
- **Sub-agent built-in calls** — the parent's MCP wiring is inherited, but built-in tool calls inside an `Agent` / `Task` invocation stay client-internal.

`mms hook` is an optional PostToolUse bridge for that client-internal path,
available for Claude Code, Codex CLI, Cursor, and Kimi Code. Claude and Codex
can receive surfaced LTM context; Cursor and Kimi are metrics-only. Claude can
also opt into guarded Bash compression, which needs the hook registered with
`--host claude` (`mms hook install --host claude --apply` writes it). Native calls still do not gain proxy
response caching, upstream retries, progressive reads, or general MCP routing,
and the hook always fails open. See the
[native-hook guide](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/native-hooks.md)
for the capability matrix, installation paths, daemon behavior, and privacy.

For multi-agent fleets, standalone surfacing can opt into the same daemon with
`MEMTOMEM_STM_SURFACING__USE_DAEMON=true`, avoiding one private LTM child per
agent while keeping proxy feedback, caching, and tuning local.

**STM does not automatically write tool responses back to LTM.** Surfacing
reads from LTM via MCP. The opt-in review-first formation integration may
submit an explicit pending candidate to a capable core, but it cannot create
durable memory before core-side approval.

Claude Code auto memory and Codex local memories are separate, client-managed
stores. Registering STM as MCP, installing `mms hook`, or running `mms import
--from codex` does not automatically index or synchronize those stores. See
[Which memory layer does what?](https://github.com/memtomem/memtomem-stm/blob/main/docs/surfacing.md#which-memory-layer-does-what)
for the ownership boundary and explicit, read-only Core ingest options.

To bring file or shell operations under STM, register an MCP server that exposes
them and steer the agent toward the proxied alias instead of the built-in. This
is the same boundary every MCP proxy lives within—not one specific to STM.

## Project-scoped MCPs (`mms project` + `mms import`)

A separate registry lets a project select which MCP definitions it wants to
expose. `~/.mms/registry.toml` and project `.mms/project.toml` files remain
independent of STM's `~/.memtomem/stm_proxy.json`. Preview the additive route
plan with `mms project route`, then use `mms project route --apply` to copy the
selected stdio definitions into the proxy with provenance and conflict checks. See
[Project-Scoped MCP Management](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/project-scoped-mcps.md).

## Tutorial notebooks

> **Try it without wiring into your AI client first.** A [quickstart Jupyter notebook](https://github.com/memtomem/memtomem-stm/blob/main/notebooks/01_quickstart_proxy_setup.ipynb) registers upstream MCP servers, calls proxied tools, verifies selective compression, and reads `stm_admin(action="proxy_stats")` end-to-end. Clone the repo, `uv sync`, and `uv run jupyter lab notebooks/` — no external services needed.

## Documentation

| Guide | Topic |
|-------|-------|
| [Documentation hub](https://github.com/memtomem/memtomem-stm/blob/main/docs/README.md) | First success → scenarios → operations → reference → architecture |
| [Getting started](https://github.com/memtomem/memtomem-stm/blob/main/docs/getting-started.md) | Install → register → doctor → first proxied tool |
| [한국어 바이브코딩 시작 가이드](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/vibe-coding-getting-started-ko.md) | Claude Code·Codex CLI 설치 → 연결 → 첫 proxied tool |
| [Operations](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/operations.md) | Diagnose setup, upstreams, surfacing, and hooks |
| [Native hooks](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/native-hooks.md) | Host capabilities, installation, daemon, and metrics |
| [Surfacing](https://github.com/memtomem/memtomem-stm/blob/main/docs/surfacing.md) | How agents recall prior context automatically |
| [Compression](https://github.com/memtomem/memtomem-stm/blob/main/docs/compression.md) | All 10 strategies — pick the right one for your content |
| [Caching](https://github.com/memtomem/memtomem-stm/blob/main/docs/caching.md) | Skip repeated work with response caching |
| [Configuration](https://github.com/memtomem/memtomem-stm/blob/main/docs/configuration.md) | Configuration sources and reference map |
| [Selection telemetry](https://github.com/memtomem/memtomem-stm/blob/main/docs/selection-telemetry.md) | Opt-in JSONL log of tool selection + execution outcomes |
| [OTLP span export](https://github.com/memtomem/memtomem-stm/blob/main/docs/otlp-export.md) | Opt-in OpenTelemetry span export with body-free attributes |
| [Use cases](https://github.com/memtomem/memtomem-stm/blob/main/docs/use-cases.md) | Reproducible scenarios and honest measurement boundaries |
| [Reviewed project resume](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/reviewed-memory-resume.md) | Project-local Pinned Context, visible adjacent context, and optional review-first memory |
| [Project-scoped MCPs](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/project-scoped-mcps.md) | Route selected project MCP definitions through STM |
| [Toolgraph policy gateway](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/toolgraph-policy-gateway.md) | Enforce a reviewed tool-eligibility bundle |
| [CLI](https://github.com/memtomem/memtomem-stm/blob/main/docs/cli.md) | Command-family and MCP-tool reference map |
| [MCP tools](https://github.com/memtomem/memtomem-stm/blob/main/docs/reference/mcp-tools.md) | Default, operator, and review-first tool arguments and metadata |
| [Proxy JSON](https://github.com/memtomem/memtomem-stm/blob/main/docs/reference/proxy-config.md) | File-backed upstream, compression, and cache configuration |
| [Selection evaluation](https://github.com/memtomem/memtomem-stm/blob/main/docs/selection-evaluation.md) | Offline replay of selection telemetry against a labelled corpus |
| [Environment variables](https://github.com/memtomem/memtomem-stm/blob/main/docs/reference/environment-variables.md) | Complete startup/runtime variable inventory and precedence |
| [Architecture decisions](https://github.com/memtomem/memtomem-stm/blob/main/docs/adr/README.md) | Accepted contracts, status, and deferral gates |

STM advertises five model-facing MCP tools by default. Eight observability and
admin actions (`proxy_stats`, `surfacing_stats`, etc.) sit behind one
`stm_admin` tool, which is advertised only when
`MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true` is set. Eager-loading
clients that turn it on pay for one tool schema, not eight. A second opt-in
tool, `stm_memory_propose`, appears only with
`MEMTOMEM_STM_FORMATION__ENABLED=true` and submits review-first candidates.

**Command map.** Setup: `mms try`, `mms init`, `mms add`, `mms remove`, `mms register`,
`mms import`, `mms eject`, `mms prune`. Inspection: `mms status`, `mms list`,
`mms health`, `mms doctor`, `mms config`, `mms stats`, `mms version`.
Tuning and runtime: `mms tune`, `mms surfacing`, `mms daemon`, `mms hook`.
Projects and hosts: `mms project`, `mms host`. Policy and telemetry:
`mms gateway`, `mms selection`. Each is documented in the
[CLI reference](https://github.com/memtomem/memtomem-stm/blob/main/docs/cli.md).

## Compatibility & deprecation policy

memtomem-stm is beta (0.x): behavior and defaults may change between minor
releases while the design settles — defaults have flipped before (e.g.
`injection_mode` `prepend` → `append` in 0.1.24). Every such change is flagged
inline in [CHANGELOG.md](https://github.com/memtomem/memtomem-stm/blob/main/CHANGELOG.md)
with a `**Behavior change**:` marker and — for releases after 0.1.31 — is also
summarized up front in that release's **Upgrade notes** block; skim that block
before upgrading (older releases record behavior changes inline only).
Machine-readable surfaces (`--json` output shapes, exit codes) only change
with an Upgrade notes entry; additive keys may appear at any time, so parse by
key, not by shape equality. Deprecated CLI commands or flags keep working with
a warning for at least one minor release before removal.

### Feature maturity

The beta core is the proxy path itself: proxying upstream MCP servers,
compressing and caching their responses, surfacing LTM memories, and the `mms`
commands that set this up. The features below are **experimental**: they work
and are tested, but have not yet seen enough real-world use to settle their
behavior, so expect larger changes there.

| Feature | Default | Why experimental |
|---------|---------|------------------|
| [Structured chunk delivery](https://github.com/memtomem/memtomem-stm/blob/main/docs/compression.md#structured-chunk-delivery) (`delivery_format="structured"`) | off | New in 0.7.0. |
| [Surfacing feedback and auto-tuning](https://github.com/memtomem/memtomem-stm/blob/main/docs/surfacing.md#feedback--auto-tuning) | on | The tuner acts only on ratings the model submits, and models have not been seen to submit them ([#1033](https://github.com/memtomem/memtomem-stm/issues/1033)), so it has not yet adjusted a threshold in practice ([#875](https://github.com/memtomem/memtomem-stm/issues/875)). |
| [Review-first memory formation](https://github.com/memtomem/memtomem-stm/blob/main/docs/surfacing.md#review-first-formation-experimental) (`stm_memory_propose`) | off | Usable only against a Core that advertises the versioned `candidate_propose` capability; already marked experimental in the surfacing guide. |
| [Toolgraph policy gateway](https://github.com/memtomem/memtomem-stm/blob/main/docs/guides/toolgraph-policy-gateway.md) | off | How `strict` treats an unprotected policy bundle is still undecided ([#707](https://github.com/memtomem/memtomem-stm/issues/707)). |
| [Selection telemetry](https://github.com/memtomem/memtomem-stm/blob/main/docs/selection-telemetry.md) and [offline tool-selection evaluation](https://github.com/memtomem/memtomem-stm/blob/main/docs/selection-evaluation.md) | off | Inputs for a ranking model that is not built yet ([#469](https://github.com/memtomem/memtomem-stm/issues/469)); the log format may change with it. |
| [Langfuse tracing](https://github.com/memtomem/memtomem-stm/blob/main/docs/configuration.md#langfuse-tracing-optional) (`[langfuse]` extra) | off | CI runs without the extra, so new Langfuse SDK releases are not exercised by the test suite. OTLP export is part of the core. |

## Development

```bash
uv sync                                                    # install dev deps
uv run pytest -m "not bench_qa_meta and not bench_qa_llm_judge and not bench_qa_sweep and not bench_qa_drift and not bench_qa_perf"   # tests (CI filter)
uv run ruff check src && uv run ruff format --check src    # lint (required)
uv run mypy src                                            # typecheck (required)
```

CI runs the same commands on every PR via `.github/workflows/ci.yml`: Python
3.12 is gated on Ubuntu and Windows, and Python 3.13 is gated on Ubuntu.
Python 3.14 is tested on Ubuntu as an experimental, advisory lane; it is not a
required branch-protection check, and its failure does not fail the workflow
(`continue-on-error`). Python 3.13 is also tested on Windows as an advisory lane
(`continue-on-error`, not a required check) until that lane is promoted (#1338). The Ubuntu 3.12 lane enforces at least 90%
branch coverage. Lint (`ruff check` + `ruff format --check`), mypy, and required
tests must pass.

## License

[Apache License 2.0](https://github.com/memtomem/memtomem-stm/blob/main/LICENSE). Contributions are accepted under the terms of the [Contributor License Agreement](https://github.com/memtomem/memtomem-stm/blob/main/CLA.md).
