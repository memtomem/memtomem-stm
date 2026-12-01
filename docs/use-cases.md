# Reproducible Use Cases

memtomem-stm is a local-first context-efficiency layer for MCP traffic. These
scenarios separate what compression, caching, and LTM surfacing each prove.
They do not assume that client-native tools pass through the MCP proxy; the
last scenario reads what the native hook recorded about those tools instead.

## Read only the useful parts of a large response

Use a deterministic document MCP server and compare the same query under
`compression=none`, `selective`, and `progressive`. Hold `delivery_format`
fixed across the comparison, or measure `legacy` and `structured` as separate
arms: [structured delivery](compression.md#structured-chunk-delivery) changes
the TOC and continuation output and is counted separately in `mms stats`.

Measure exact response characters, a named tokenizer's input tokens, whether
the question remains answerable, additional `stm_proxy_select_chunks` or
`stm_proxy_read_more` calls, and end-to-end p95 latency. Selective and
progressive retain a way to retrieve source content; they do not guarantee
that an agent will request every omitted section.

Place a named "needle" fact in a late section and assert both exact retention
and answerability. Run the same fixture without a query and with an advertised
`_context_query`; this distinguishes ordinary head bias from query-aware
quality. Treat a missing needle as a release-gate failure even if the aggregate
compression ratio improved.

## Resume a project with reviewed memory

With a core that advertises `context_compose` schema 2 or later, pre-load a
project decision, start a new agent session, and compare surfacing disabled
versus enabled. Schema 3 also makes the nearest adjacent context visible.
Measure the number of tool calls and time to the first correct answer, retrieval precision,
duplicate re-surfacing, and surfacing latency.

STM retrieves and delivers the memory. The core owns storage, privacy, scope,
review, and context composition. STM does not automatically turn arbitrary
tool output into durable memory.

Follow the copy/paste [reviewed project resume guide](guides/reviewed-memory-resume.md)
for the complete project-local Pinned Context and optional review-first flow.

## Avoid repeated upstream reads

Register a read-only MCP tool that records its invocation count and adds a
fixed delay. Run one cold call followed by 20 identical calls with caching off
and on. Measure upstream invocation count, cache hit rate, cold/warm latency,
and response equality.

Caching avoids upstream I/O and latency. Model-input reduction comes from the
cached compressed response, not from the cache hit itself. Write-like,
credential-bearing, mixed-content, error, and transient-key responses are not
assumed cacheable. Successful text responses with JSON-safe
`structuredContent` or result `_meta` should hit cache v6 and reproduce the
envelope exactly.

## Share one local LTM connection across agents

Start several STM clients with identical effective LTM configuration and
compare private surfacing children with
`MEMTOMEM_STM_SURFACING__USE_DAEMON=true`. Measure child count, total RSS,
warm-up time, pass-through during warm-up, and surfacing p95.

The daemon shares the LTM connection. Each proxy still runs its own surfacing
engine and keeps its rate limits and surfacing result cache in its own memory.
On disk, proxies on the default paths share the response cache and feedback
database files when those stores are enabled, and tuned surfacing thresholds
are saved in the feedback database and read back when a proxy starts its
auto-tuner. This is not remote HA or multi-tenant infrastructure.

Use `mms daemon status --json` to record `queue.active`, `queue.queued`,
`queue.in_flight`, `queue.concurrency`, queue capacity, and cumulative busy
rejections beside latency percentiles. The daemon runs up to
`daemon.max_concurrent_ltm_ops` LTM operations at once against one warm MCP
session; `in_flight` sitting at `concurrency` while `queued` grows is the
evidence that raising the bound — or introducing a session pool — is the next
step rather than a guess.

## Give each agent role its own tool set

When a reviewer and an implementer reach the same upstream, a Toolgraph policy
bundle per role lets one strict STM registration per role advertise and
dispatch only the proxied tools that role is granted. The
[policy gateway guide](guides/toolgraph-policy-gateway.md#give-each-agent-role-its-own-tool-set)
gives the steps. The gateway is experimental and off by default.

The registration, not the caller, carries the role, and the two processes
still share STM's caches and metrics unless configured otherwise; the guide
says what that sharing changes.

## See where native-tool output goes

A host's built-in tools never reach the proxy, so the scenarios above do not
measure them. With the native hook
[installed](guides/native-hooks.md#install-or-remove-a-hook) on a host, each
call the hook records adds a metrics row, and `mms stats --source hook` totals
the rows by host and tool. [`mms stats`](cli.md#stats) describes the fields,
the row cap and what each total covers, and the
[native-hook guide](guides/native-hooks.md#host-capabilities) says which
hosts can replace output.

This is an inventory, not a savings or token claim, and not a comparison
between hosts: which tools a hook sees depends on the host and on how the hook
is registered, a row carries the host's own name for the tool, and it counts
the characters of the hook's text form of a result. A row written by the
current hook holds the host, the tool name, character counts, the compression
decision and a timestamp, never the tool's arguments or output. Recording is
best effort, so a call count is a count of rows, not of how often a tool ran.

## Common evidence rules

- Compare direct upstream, STM passthrough, and STM feature-on separately.
- Record core and STM versions, fixture hashes, tokenizer identity, and config,
  including `delivery_format`.
- Report answer quality and additional round trips beside any size reduction.
- Label each example as MCP-routed or hook-observed; built-in `Read`, `Bash`,
  or editor tools may bypass the proxy.
- Treat static and Unicode runtime token estimates as estimates, not provider
  billing counts.
- The rules above that name upstreams, core, fixtures, tokenizers, or
  `delivery_format` are for MCP-routed examples. For the hook-observed
  scenario, record the host and STM versions and the hook registration.

## First-use pilot

Give ten developers who already use an MCP server the same STM start link.
Start the timer when they open it. Record whether each participant completes
the trial, then makes a verified proxied call on their own server within ten
minutes without coaching. Confirm with the per-tool count before and after the
lookup. Count only calls to the participant’s own MCP server. Ask participants to
confirm a second real lookup on a different day within seven days. Record the
first step where anyone stopped and their reason. Pilot targets are seven
first calls and four return users out of the original ten. These are targets
for a future pilot. Participants can share counts without sharing tool output.
