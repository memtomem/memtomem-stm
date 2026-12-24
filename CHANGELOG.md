# Changelog

All notable changes will be documented in this file.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)

Releases whose entries carry a `**Behavior change**:` marker open with an
**Upgrade notes** block summarizing them — read that block first when
upgrading. The convention starts after 0.1.31; older releases record behavior
changes inline only. See the deprecation policy in
[README](README.md#compatibility--deprecation-policy).

## [Unreleased]

### Changed

- `mms stats`: each count on a hook `status:` line is followed by the original
  chars of the calls it counts, for example
  `status: below_threshold 6,210 (21,292,943 chars), ineligible_tool 969 (42,111,802 chars)`.
  `hook_status` in `--json` already carried the chars per status; the text
  report printed the calls only, so the chars of calls a status rules out
  could not be read off it. Trimmed calls whose status was not kept keep their
  chars too. **Behavior change**: every entry of a `status:` line now ends
  with `(N chars)`, `status not kept N` included, and each `by_host` entry of
  `hook_status` in `--json` has one more key, `status_not_kept_chars`, a number
  when `scope` is `all_time` and `null` under `retained`. The first `chars:`
  line and its ratio are unchanged (#1859, issue #1849).

## [0.8.4] — 2026-12-24

### Upgrade notes

- **Restart your MCP hosts. A daemon that 0.8.3 or earlier started is no
  longer reached.** With the default hook settings the next eligible hook
  call has a new one started and gets no memories itself; with
  `hook.auto_spawn=false`, start one with `mms daemon start` in the
  environment the hook runs in (on macOS and Linux, `--hook-command claude`
  applies the installed Claude Code hook's options on top). An old daemon
  whose `daemon.idle_timeout_seconds` is `0` or `inf` never exits by itself:
  stop it as the [Upgrading runbook](docs/guides/operations.md#upgrading)
  describes (#1820).
- **`mms add --import` (`--from-clients`) rejects `--transport`,
  `--compression` and `--max-chars`,** which it never read. Drop the option
  to get the entries it saved before (#1856).
- **The `langchain` extra needs `langgraph-sdk>=0.4.16` and
  `langsmith>=0.16.11`.** An environment that pins either lower no longer
  resolves with the extra (#1837).
- **`extract_fields` writes `"..."`, not `""`, for a top-level string value it
  leaves out of an object,** including the objects `auto` sends to it. The
  markers take part of the budget, so a neighbouring value or a trailing key
  can be shortened or dropped where it fit before. An object that fits the
  budget as one-line JSON is now returned whole. The response cache is
  emptied once, on its first successful open after the upgrade (#1855, #1860).
- **Probe errors, and what setup commands report under `--json`, show
  `<REDACTED>` in more places:** for a configured URL's credentials or the
  whole URL (#1841), and for its query, fragment and parameter values of four
  or more characters (#1843). Where configured values are redacted,
  ones that overlap become one `<REDACTED>` (#1830).
- **`mms doctor`, `mms health`, `mms init` and `mms add` keep a probed stdio
  server's stderr out of their output.** A failed probe prints at most its
  last 20 non-blank lines, each cut to 500 characters, or only a note when
  there is more than 1 MiB (#1829).
- **`mms doctor` and `mms health` name a missing stdio LTM command on the
  shared-daemon route** when no daemon answers; `--json` gains
  `ltm_command_missing` there (#1828).
- **`mms doctor` no longer says LTM-dependent features are disabled when all it
  found is that no daemon answers** for the settings it resolved; it points to
  `mms daemon status` (#1853).
- **`mms doctor` finds STM registered as `mms`,** and when a host lookup gives
  no answer and no registration is found, it says the registration could not be
  determined instead of advising `mms register`. Each lookup may now run for
  `--timeout` seconds, at least 5 (#1850).
- **A passing `description budget` row in `mms doctor` is one short verdict,**
  in the `--json` `detail` too (#1852).
- **The tuning hints of `mms status` and `mms doctor` name the window a
  preview reads,** and so does a text-mode `mms tune` that finds nothing to
  recommend and skipped nothing (#1851).
- **`mms stats` prints what surfacing added to MCP calls and cache hits, and
  counts trimmed hook and MCP calls under `--all-time`.** The metrics DB gains
  columns, tables and triggers the next time the MCP server, `mms tune` or
  `mms hook` opens it; `--json` gains `mcp_surfacing` and the cache's
  `surfacing`, and `hook_surfacing` can hold counts under `--all-time`, where
  it was `null` (#1819, #1822, #1824).
- **`mms stats --all-time` no longer fails on a rollup trigger whose SQL is
  not valid UTF-8,** and the documented schema rebuild repairs it (#1824).
- **The cache `hit rate` line reads `n/a (no storable lookups)`** when every
  recorded lookup was unstorable (#1838).
- **`mms try` prints five more lines and a shorter question** (#1823, #1842,
  #1844), and fails with `Local comparison failed` when the surfaced response
  has no memory block (#1823).
- **A newly run `mms init --demo` writes `tool_overrides` for the bundled
  thread** and ends with a request to give your client. An existing config and the `--json`
  output are unchanged (#1844).
- **A memory block rendered again after a failed surfacing-event write can
  hold fewer memories:** only those the first render delivered (#1835).

### Added

- `mms try` shows memory surfacing. After the compression comparison it reads
  the bundled issue once more with surfacing on, against a bundled stand-in
  for the LTM server (`memtomem_stm.demo_ltm_server`, one `mem_search` tool
  that returns one fixed memory), and prints the memory STM added to that
  response. The character counts are still measured with surfacing off.
  **Behavior change**: the output has two more lines for this, a label and the
  memory,
  and the command now also fails with `Local comparison failed` when that
  response carries no memory block (#1823).
- `mms try` names the settings it ran under and the defaults for a server you
  add. Its second line states the trial's settings (selective compression with
  a configured budget of 2,000 characters) and its last line the defaults a
  server added with `mms add` or `mms add --import` runs under (`auto`
  compression with a configured budget of 16,000 characters, unless the config
  sets another). The bundled thread fits that budget, so under those defaults
  STM does not compress it; the README and `docs/getting-started.md` now say so.
  **Behavior change**: the output has two more lines besides those #1823 adds,
  the second and the last (#1842).
- `mms init --demo` saves the bundled issue thread with the settings `mms try`
  reads it under, so a client set up by it gets the read the trial shows: a
  table of contents first, then the section it asks for with
  `stm_proxy_select_chunks`. The settings are a tool override on
  `demo_issue_thread` (selective compression, a configured budget of 2,000
  characters), so each read of the thread returns its own selection key and is
  not served from the response cache; the server entry keeps `auto`, and
  `--lang ko` still adds its token budget beside it. Before, the thread came
  back uncompressed, or under `--lang ko` truncated, without its last section.
  The README, the getting-started guide and the Korean guide give the request
  to make, and the two guides show the `mms stats --week` line it leaves. The
  question is now "What was the final decision?" in the guides and in `mms
  try`: a client asked for the evidence as well can request every section and
  receive more text than the direct call.
  **Behavior change**: a newly run `mms init --demo` writes `tool_overrides`
  into the `demo` entry (an existing config is not changed) and its output
  ends with two more lines, the request to give the client; `--json` output is
  unchanged. `mms try` prints the shorter question on its first line and one
  more line before `Try your own MCP`:
  `New setup? See this in your client: mms init --demo --client auto`
  (#1844).
- `scripts/stm_trial.py --preflight`, `--analyze` and `--replay` (a
  source-tree utility, not in the wheel) analyse the holdout trial.
  `--preflight` checks, without reading an arm or an outcome, that the key and
  frozen stoplist match the trial record, every eligibility flag of an
  assigned memory is 0 or 1, the latest extractor run finished, no assignment
  predates the freeze, no extractor gap outlasts the recorded stats retention,
  the frozen target is reached and follow-up has run. `--analyze` refuses
  unless those pass, then estimates the shown-minus-withheld difference for
  both outcomes with missing-outcome bounds and a stream bootstrap interval,
  and prints one document holding a report and a per-stream count export.
  `--replay` recomputes every number the export determines, with the report's
  seed, without either database. The estimators live in
  `memtomem_stm.surfacing.trial_analysis`, and
  `memtomem_stm.surfacing.trial.event_facts` reports per-event facts for
  events the outcome resolver skips (#1818).
- `surfacing.block_style` (`MEMTOMEM_STM_SURFACING__BLOCK_STYLE`, default
  `full`) chooses how much the injected memory block carries besides the
  previews. `compact` replaces the rating lines with one copyable
  `stm_surfacing_feedback` call, leaves the memory id off each bullet, and
  leaves the namespace badge off a retrieved memory whose namespace the call's
  repository scope searched; a badge it keeps is written `[ns:<namespace>]`.
  It also previews a retrieved memory that opens with a recognized YAML
  frontmatter block followed by a body from its `description:` line, if it has
  one, and its body instead of from its first keys (#1831, issue #1827); not
  under `surfacing.result_format=compact`. A compact block with a rating
  handle lets the agent rate the block as a whole and gives it no id to rate
  one memory with, and under a tight `max_injection_chars` compact can keep a
  memory that `full` cuts. `full` renders the block it rendered before, except
  after a failed surfacing-event write (#1835, below).
  **Behavior change**: the setting is part of the daemon's config
  fingerprint, so after upgrading, a hook (or a proxy with
  `surfacing.use_daemon`) no longer reaches a daemon 0.8.3 or earlier
  started, whether or not the setting is set. With the defaults
  (`hook.auto_spawn`, `hook.fallback=skip`) the first eligible hook call that
  finds no daemon has a new one started and gets no memories itself. The earlier
  daemon exits once idle (`daemon.idle_timeout_seconds`, 900 by default; `0`
  never). To stop it sooner, follow the
  [Upgrading runbook](docs/guides/operations.md#upgrading): on macOS and
  Linux `mms daemon stop --all` targets the daemons of every config under
  the data directory, the current one included; on Windows it does not
  signal a daemon under another fingerprint, so end that process from Task
  Manager (#1820).
- `mms stats` shows what surfacing added on the MCP path, not only on hook
  calls: a `surfacing added` line under the MCP figure with the net over the
  calls that recorded it, one under `Structured delivery` without a net, and
  one in the cache block for responses served from the cache, which are
  surfaced again but write no metrics row (#1819, issue #1811).
  **Behavior change**: successful MCP rows now store `surfacing_added_chars`,
  and `proxy_cache_daily` gains three columns the next time the MCP server,
  `mms tune` or `mms hook` opens the metrics DB. `mms stats` prints the new
  lines when there are successful MCP calls or cache hits to describe
  (`surfacing added: not recorded on …` when all of them are from before the
  upgrade; for cache hits, once the table has the columns), and `--json` gains
  `mcp_surfacing` in each compression summary and `surfacing` in `cache`. The
  cache line is all-time; for the MCP and structured lines under `--all-time`
  see the entry for issue #1821 below.
- `mms stats --all-time` shows what surfacing added to hook calls, trimmed
  ones included. Their sizes are kept in a new daily table fed by a delete
  trigger; calls the daily rollup had already counted by then are counted
  apart, as having no usable value, not as zero (#1822, issue #1812).
  **Behavior change**: the next time the MCP server, `mms tune` or `mms hook`
  opens the metrics DB it creates `proxy_metrics_hook_surfacing_daily` and two
  triggers. After that `--all-time` prints the hook `surfacing added` line, and
  `--json --all-time` carries the counts in `hook_surfacing` where it had
  `null`, which it keeps while the table does not agree with the daily rollup.
  In the `mcp` summary it is all zeros instead of `null` right away, whenever
  the all-time totals are available and the DB has the column.
- `mms stats --all-time` shows what surfacing added to MCP calls and structured
  deliveries too, trimmed ones included. Calls trimmed before their sizes were
  kept get a line of their own instead of counting as zero (#1824, issue
  #1821).
  **Behavior change**: the next time the MCP server, `mms tune` or `mms hook`
  opens the metrics DB it creates `proxy_metrics_mcp_surfacing_daily` and two
  triggers. After that `--all-time` prints the MCP and structured `surfacing
  added` lines, and `--json --all-time` carries the counts in `mcp_surfacing`,
  which stays `null` while the table does not agree with the daily rollup. In
  the `hook` summary it is all zeros, whenever the all-time totals are
  available and the DB has the column. Its `not_kept_calls` counts the
  successful calls whose value was not kept; it is `0` without `--all-time`.

### Changed

- `mms doctor` prints a short `description budget` row when there is nothing
  to change. Each passing row repeated the cap arithmetic, a sentence on which
  level binds and a three-sentence scope note — about 700 characters per
  upstream — which buried the rows that did warn. **Behavior change**: a PASS
  detail is now `all N assessed descriptions fit whole (longest L chars); cap
  C = min(server …, global …[, host …]); as of the next start; exposure
  filtering and any host-side cut are not measured`. It says "assessed", and
  names tools hidden by config as not counted; when every discovered tool is
  hidden it says so instead of `all 0 … (longest 0 chars)`, and with nothing
  probed it keeps the reason truncation was not assessed. WARN rows keep
  the full text, whose scope note now says the effective configuration, not
  the config file. `--json` `detail` changes with the text; ids, labels and
  statuses do not (#1852).
- deps: the `langchain` extra requires `langgraph-sdk>=0.4.16` and
  `langsmith>=0.16.11`, the releases in which each stopped depending on
  orjson. orjson's advisories PYSEC-2026-4403 to -4406 have no fixed release,
  and the earlier floors (`0.4.4` and `0.8.18`) let an install of the extra
  resolve a release that requires it. The extras and dev dependency audits no
  longer ignore PYSEC-2026-4403, -4405 and -4406: the locked closure holds no
  orjson. **Behavior change**: installing or upgrading
  `memtomem-stm[langchain]` moves an older langgraph-sdk or langsmith up to
  at least these releases, which require meteorjson where they required
  orjson; an environment that pins either below its floor no longer resolves.
  Nothing changes without the extra (#1837, issue #1759).

### Fixed

- `mms doctor` no longer concludes that memory surfacing is disabled from one
  unanswered daemon probe. With the shared-daemon route and no daemon for the
  settings doctor resolved, the `ltm server` row said LTM-dependent features
  "are disabled" — also while a hook started with other `MEMTOMEM_STM_*`
  settings was being served by a daemon of its own. **Behavior change**: in
  that one case the WARN detail says, where the "are disabled" sentence was
  and before the route note that follows it, that doctor reached no daemon
  for the settings it resolved, that this alone does not show surfacing is
  off, and that `mms daemon status` can show a daemon under other settings in
  the same data directory. Every other cause (surfacing disabled, a missing
  LTM command, an unusable discovery key, a daemon that answers without a
  warm LTM, the direct route) keeps its text, as do the status and the next
  step (#1853).
- `mms status`, `mms doctor` and `mms tune` say which window a tuning preview
  reads. The readiness hint counts the retained MCP calls eligible for tuning,
  whatever their age, and sent the reader to `mms tune`, which analyses the
  last 24 hours by default, so the hint could say tools were ready while the
  command answered only `No recommendations.` **Behavior change**: the `Tuning :` line of
  `mms status` reads `N tool(s) have 5+ retained samples; mms tune previews
  the last 24h (a larger --since-hours widens it)` (with backticks around
  `mms tune`) in place of `ready for N tool(s); run mms tune to preview
  recommendations`; doctor's `compression tuning` detail carries the same
  clause; and a text-mode `mms tune` that finds nothing to recommend, skipped
  nothing and was given a positive, finite window prints
  `Analysed the last <N>h; a larger --since-hours widens the window.` before
  its last line, which is still `No recommendations.` `mms status --json` and
  `mms tune --json` are unchanged; in `mms doctor --json` the same check's
  `detail` carries the new text, with the document's shape as before (#1851).
- `mms doctor` finds STM registered under the name `mms`, and no longer reads
  a slow host lookup as a missing registration. The `host registration` row
  asked Codex and Claude Code for `memtomem-stm` only, so a registration under
  the shorter name that `mms add` and the CLI reference suggest was reported
  as not detected, with `mms register` as the next step — which adds a second
  entry. `claude mcp get` also starts a registered server before it answers,
  and a gateway that took 5 seconds or more to start ran out the lookup's
  wait and read as unregistered. **Behavior change**: when no registration
  is found under `memtomem-stm`, the row looks for `mms`, in `.mcp.json` and
  on the hosts that answered the first lookup, and passes with
  `(a server named 'mms')` after the host; each lookup may run for
  `--timeout` seconds (at least 5); when no registration is found and a
  lookup timed out or could not be run, the WARN says the registration could
  not be determined and names that lookup as the next step, not
  `mms register`; the not-detected detail names both names; and a
  `.mcp.json` key whose entry is not an object no longer counts (#1850).
- `extract_fields` marks a string value it leaves out of an object. Such a
  value was written as `""`, the same as a value that is empty in the source;
  it is now `"..."`, the notation a shortened value already ends with. A string
  whose JSON form is no longer than the marker's is kept as it is, so a
  top-level `""` is always a value the source had. A top-level number over 80
  characters long that is left out is marked the same way. This reaches every
  object `auto` sends to `extract_fields` and every tool configured with it.
  **Behavior change**: each marker takes 3 characters of the budget, and the
  content given up for them is not bounded by that. At a budget where a sibling
  value fit exactly, that sibling can become the shortened one; an object whose
  keys-only form fit by fewer characters than its markers need drops trailing
  keys into the `_truncated` marker, or comes back as `{}` when that marker
  does not fit either. A short string kept as it is takes its own length too,
  with the same effect. When a result ends up below the retention floor this
  way and the response is longer than one chunk, STM first tries to deliver a
  first chunk with a `stm_proxy_read_more` key instead of the compressed JSON;
  if that fails, the response can be cut without a key. The marker covers
  top-level values only: a nested object that is shortened can still lose
  trailing keys with no mark, and a source value that is literally `"..."`
  reads the same as a marked one. An object that fits the budget as one-line
  JSON is now returned whole; before, one whose container placeholders (`"[1
  items]"` for `[0]`) are longer than the containers could lose keys, or come
  back as `{}`, at a budget it fit. The response-cache key schema moves to v13,
  so the cache is emptied once on its first successful open after the upgrade;
  without that a hit could still return the old `""` (#1855, #1860).
- The next open by the MCP server, `mms tune` or `mms hook` after the schema
  stamp is cleared repairs a metrics rollup trigger whose stored SQL is not
  valid UTF-8, which only an edit from outside STM can cause. Before,
  `mms stats --all-time` could not read the totals of such a DB, and once the
  stamp was cleared every open failed, so no metrics were recorded.
  **Behavior change**: the all-time read of such a DB no longer fails. Until
  the repair it leaves out, or counts from retained rows only, what the
  damaged trigger keeps. Repairing the compression trigger moves the date
  from which its totals are known to be complete (#1824).
- `mms doctor` and `mms health` name a missing LTM command on the shared-daemon
  route. On an install without memtomem, doctor's `ltm server` row said only
  that the shared daemon was not reachable and advised `mms daemon status`,
  which printed `stopped`. **Behavior change**: when no daemon answers and the
  configured stdio command (default `memtomem-server`) is not on `PATH`, the
  error starts with `<command> not on PATH`, and doctor's next action is to
  install memtomem, or to correct the setting when it names another command. A
  running daemon keeps its diagnosis and advice; if its LTM is cold, the error
  adds that the command is not on `PATH` here. The daemon-route status block in
  `--json` gains `ltm_command_missing`, true only when no daemon answers and
  the command is missing, and `mms health` escapes control characters in the
  LTM error (#1828).
- `mms doctor`, `mms health`, `mms init` and `mms add`, when they probe an
  upstream, keep a stdio server's stderr out of their output. A server's
  startup banner or an npm notice used to print before or inside the report.
  **Behavior change**: nothing is shown for a server that answers. For one that
  fails, its last 20 non-blank stderr lines, each cut to 500 characters, are
  printed to stderr after the probe, prefixed with `[<server>]` and with
  control characters escaped; above 1 MiB only a note is printed. Redaction
  of the secrets configured for that server is best effort. Before, all of it
  was passed through as written (#1829).
- Redaction of configured values in error text replaces values that overlap
  each other as one span. **Behavior change**: such a span shows a single
  `<REDACTED>` (#1830).
- Probe errors replace the credentials in a configured URL together with the
  other configured values. **Behavior change**: in these errors, and in the
  errors and stderr messages of setup commands run with `--json`, `<REDACTED>`
  replaces the credentials (`***` before in probe errors), or the whole URL
  when its credentials cannot be told apart from the rest of it (#1841).
- The same errors also replace the query and fragment of a configured URL, and
  the values of their parameters, when these have four or more characters.
  **Behavior change**: they show as `<REDACTED>`, including where an ordinary
  parameter value appears elsewhere in the error (#1843).
- A memory block rendered again after a failed surfacing-event write lists
  only the memories the first render delivered. The second render leaves the
  rating lines out, and under a tight `max_injection_chars` the room that
  freed let it list memories the first render had cut. Those reached the
  agent without a session dedup claim, a `seen_memories` row or a place in
  the webhook payload, so the same session could be shown them again. It
  takes a failed event write and a block that holds more memories without
  the rating lines than with them. **Behavior change**: in that case the
  response carries the memories the first render delivered, fewer than
  before, and `... (memory block truncated)` stays the last line of the
  memory block, with no `**Working Memory:**` line after a memory that was
  cut. A block that held every memory and lost only `**Working Memory:**`
  lines can still show more of those the second time (#1835, issue #1825).
- `mms stats` no longer ends the cache `hit rate` line with a trailing
  `of storable lookups` when there are none. **Behavior change**: when every
  recorded lookup was unstorable, the line reads
  `hit rate: n/a (no storable lookups)`; it read
  `hit rate: n/a (no storable lookups) of storable lookups`. The line with a
  percentage is unchanged (#1838).
- `mms add --import` rejects `--transport`, `--compression` and `--max-chars`.
  The import never read them: it takes each entry's transport from the
  discovered definition and writes `auto` compression and no budget, so an
  import given one of them saved the same entries as one without it.
  **Behavior change**: an `--import` / `--from-clients` command that was
  accepted with one of the three, including a value equal to the option's
  default (`--compression auto`, `--transport stdio`), now stops with a usage
  error (exit 2) that names the option, before the config is written. Drop the
  option to get the entries the command saved before (#1856, issue #1845).

## [0.8.3] — 2026-12-19

### Upgrade notes

- **Restart the hook daemon and your MCP hosts after upgrading.** A daemon
  started by 0.8.2 speaks the same protocol (v9), so an upgraded `mms hook`
  keeps using it, and a running MCP server keeps the old code until its host
  restarts it. Until then the #1802, #1808 and #1814 changes below do not
  reach those processes. Run `mms daemon stop --all`, which stops the
  daemon under every config; the next hook call starts a fresh one. A bare
  `mms daemon restart` reaches only the current shell's config, and the
  Claude Code hook's daemon can run under another (`mms daemon status
  --hook-command claude` shows it). Then restart each MCP host.
- **Upstreams and the LTM receive STM's trace id in the request `_meta`, not
  as a `_trace_id` argument.** Read it from `_meta["com.memtomem/trace_id"]`.
  A `_trace_id` argument the client sends now reaches the upstream unchanged,
  and the response cache is emptied once on its first open after the upgrade
  (#1814).
- **A credential label the surfacing query's first-sentence cut drops is
  checked against the text sent after it.** When a free-text argument's cut
  leaves out a label such as `password`, and that value joined to the next
  part of the query with text in it matches a sensitive-content pattern
  (`… the password` followed by `=…`), the call is now skipped as
  `sensitive_query` instead of sending that text to the LTM (#1802).
- **`mms eject` tells a boolean from a number.** A host entry that differs
  from the captured original only in holding `true` for `1`, `false` for `0`,
  or the reverse, no longer counts as identical, so an eject that removed the
  STM entry now exits 1 and keeps it. When the two entries name
  the same server, `--accept-schema-loss` removes the STM entry anyway. When
  either has no command or URL, `--force` writes the captured value (#1798).
- **`mms stats` counts the surfacing-feedback database the environment names
  under a broken proxy environment.** With a rejected bare
  `MEMTOMEM_STM_PROXY` block or another invalid `MEMTOMEM_STM_PROXY*`
  variable, and the rest of the settings valid, the Surfacing block now reads
  `MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH` instead of
  `~/.memtomem/stm_feedback.db`, so its path and counts can change (#1800).
- **A surfacing call over the dropped-label check's budget is logged at
  DEBUG.** At `MEMTOMEM_STM_LOG_LEVEL=DEBUG` the proxy server and the hook
  daemon log one more line for such a call; an in-process hook call does not.
  Such a call yields no query, counted as `no_query` like a call whose
  arguments give none (#1802, #1807, #1808).
- **`mms host status --help` and `mms host sync --help` read differently.**
  Only their text changes: status defines its five drift states, and sync
  lists its read-only and mutating states as lists. Neither command behaves
  differently (#1801).
- **`mms stats` prints a `surfacing added` line under the hook figure.** The
  MCP server, `mms tune` and `mms hook` add a `surfacing_added_chars` column
  to `proxy_metrics` the next time they open it; `--json` gains
  `hook_surfacing` in each compression summary, and `--help` says why
  `--all-time` leaves the line out (#1809).
- **A tool call in flight across an internal stop and start of its server
  keeps the upstream value in `structuredContent.result`.** The text block is
  still compressed; the SDK text copy is not rewritten for such a call, even
  when the server keeps its `prefix`. A reconnect is not such a replacement
  (#1799).

### Added

- A surfacing call that yields no query because the dropped-label check would
  read more than its budget is now logged at DEBUG, by
  `memtomem_stm.surfacing.context_extractor`, with the lengths that decided it
  and no argument text. `no_query` also counts calls whose arguments give no
  query, so stats and the opportunity log cannot tell the two apart
  (#1808, issue #1805).
  **Behavior change**: at `MEMTOMEM_STM_LOG_LEVEL=DEBUG` the proxy server and
  the hook daemon log one line for such a call. A hook call that runs in
  process (`--no-daemon`, `hook.use_daemon` false with no daemon flag, or the
  `cold` fallback) prints nothing below WARNING, so it logs nothing here. No
  skip label is added, and `stm_admin(action="surfacing_stats")` and the
  opportunity log keep their format. The log line adds no count; the
  `no_query` and `sensitive_query` counts move with the #1802 check itself.
- `mms stats` shows what surfacing added to native-tool (hook) calls beside
  what hook compression saved on them: a `surfacing added` line under the hook
  figure, with the net over the calls that recorded it. `mms hook` now stores
  the size of the surfaced context it had on its own `proxy_metrics` row, in a
  new `surfacing_added_chars` column, added the next time the MCP server,
  `mms tune` or `mms hook` opens the metrics DB (`mms stats` only reads it, and
  shows no line until then). Hook rows only,
  retained rows only: the line is left out under `--all-time`. `--json`
  carries it as `hook_surfacing` in each compression summary (#1809).
  **Behavior change**: the first time the MCP server, `mms tune` or `mms hook`
  opens `proxy_metrics` it adds the `surfacing_added_chars` column. Once the
  file has it, `mms stats` prints one more line under the hook figure when
  there are retained hook rows (`surfacing added: not recorded on …` when
  none of them recorded it), `--json` gains `hook_surfacing` (`null` under
  `--all-time` or without the column), and `mms stats --help` says why
  `--all-time` leaves the line out.

### Fixed

- A call to a tool that does not declare `_trace_id`, on an upstream that
  rejects arguments its tool schema does not declare, failed behind STM,
  because the proxy added a `_trace_id` argument to each upstream
  `tools/call` (FastMCP 2.14.5 replies `Unexpected keyword argument`). The
  trace id now travels in the request `_meta`, under
  `com.memtomem/trace_id`, on upstream calls and on the surfacing client's LTM
  calls alike; STM adds no trace metadata to a call that has no trace id
  (#1814, issue #1813).
  **Behavior change**: an upstream or LTM server that read the `_trace_id`
  argument no longer receives it and must read the `_meta` key instead. A
  `_trace_id` argument the client sends is forwarded as sent; before, STM
  replaced it with its own id. On a call that reaches the upstream, the
  internal consumers of its arguments (surfacing, auto-index, extraction) still
  see STM's id as `_trace_id`, as before. The
  response-cache key schema moves to v12, so the cache is emptied once on its
  first successful open after the upgrade: a row could hold an upstream's reply
  to the argument this version no longer sends.
- The surfacing query check sees a credential label that the first-sentence
  cut drops from a free-text argument when the next argument's value is sent
  right after it (`… Then use the password` and `=…`). Each argument is
  scanned alone and the query only after the cut, so neither saw the pair, and
  the value was sent to the LTM. Each value the cut shortens is now also
  scanned whole together with the next part of the query that has text in it
  (#1802, #1807, issues #1763 and #1803).
  **Behavior change**: such a call is refused with the `sensitive_query` skip,
  recording the digest and token count of that scanned text. A value the cut
  drops is never joined to a label before it: this check reads only the text
  after each value. Values whose cut is empty all share the next part, so the
  check is budgeted: when it would read more than twice the characters it is
  built from, the call yields no query (`no_query`) before any of that text is
  scanned. A shortened value with no sent part after it is not scanned again,
  since every argument was already scanned whole: it adds no scan cost to the
  budget, though its length still counts toward what the check may read. Over
  271,566 recorded tool calls no call reached that budget.
- The SDK text copy of a tool result (`structuredContent: {"result": …}`) is
  checked under the name and connection the call was dispatched on. A call in
  flight across an internal stop and start that gave its server another
  `prefix` was checked under the new name, so a client whose listing gave the
  old name a constrained schema could receive the rewritten value. A call
  whose connection was replaced before its response was assembled now keeps
  the upstream value (#1799, issue #1766).
  **Behavior change**: when an internal stop and start replaced the call's
  connection, its `structuredContent.result` holds the upstream value instead
  of the compressed text, whether or not the server's `prefix` changed; its
  text block is compressed as before. A reconnect keeps the same connection
  and does not change this.
- `mms eject` compares the host entry with the captured original as JSON
  values, at any depth. It used Python equality, where `1` and `true`, and
  `0` and `false`, are equal, so a host entry that differed only that way
  passed as identical and the STM entry holding the original value was
  removed (#1798, issue #1796).
  **Behavior change**: when the two entries name the same server, eject now
  exits 1, keeps the STM entry and lists the path as `(changed)`;
  `--accept-schema-loss` still removes the STM entry. When either entry has no
  command or URL, eject refuses it unless `--force`, which now writes the
  captured value. `1` and `1.0` still count as equal.
- `mms stats` reads the surfacing-feedback database that
  `MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH` names when the settings build fails
  on a `MEMTOMEM_STM_PROXY*` variable, a rejected bare `MEMTOMEM_STM_PROXY`
  block included. It fell back to the default database, so a run reported as
  `env_rejected` could count another database's surfacing rows
  (#1800, issue #1637).
  **Behavior change**: under such an environment the Surfacing block's path
  and counts come from the configured database. The default one is still read
  when the settings cannot be built even without the proxy variables (an
  invalid `MEMTOMEM_STM_SURFACING__*` value, for example).
- `mms host status --help` now defines the five states (`unchanged`,
  `changed`, `removed_at_host`, `no_baseline`, `not_inspected`), so the pointer
  in `mms host sync --help` leads to a definition. The sync help lists
  `not_inspected` under the read-only states, prints the read-only and mutating
  lists as lists instead of running text, and no longer shows
  `import_state.entries` and `registry.servers`. Its Atomicity paragraph says
  what the next `--apply` repairs after a crash between the two writes: orphan
  baselines and missing ones with a matching host entry, not an interrupted
  RESTAMP, which needs `--apply --force` again (#1801, issue #1797).
  **Behavior change**: only the text of these two `--help` outputs changes;
  what either command does is unchanged.

## [0.8.2] — 2026-12-16

### Upgrade notes

- **`mms hook` leaves Bash output that Claude Code saved to a file alone.**
  With the opt-in Bash output replacement on, saved output that STM would
  otherwise have replaced (over `max_chars`, not already compressed, and not
  an `unsafe_result`) is recorded with the new status `host_persisted` and no
  saving, and the model's preview no longer starts with STM's
  `⟦stm-compressed⟧` marker. Saved output that STM used to decline as
  `retention_guard` or `budget_too_small` is now counted as `host_persisted`
  too; saved output that is `below_threshold`, `already_compressed` or
  `unsafe_result` keeps that status (#1790).
- **A disabled cache deletes the earlier row in two more cases.** With a tool's
  resolved cache TTL at `0` or less, a call that is cancelled (#1784) or that
  `stop()` overtakes (#1785) now deletes the response-cache row an earlier
  positive TTL left for the same call, so that row no longer answers once the
  TTL is made positive again. Positive-TTL behavior is unchanged.
- **Two CLI outputs change.** `mms stats --json` sets `compression.error` and
  `cache.error` for a metrics DB path the OS cannot examine, on every Python
  version, and the text output prints `unreadable: <error>` under Proxy /
  Cache (#1781). `mms import --help` prints the `--from` default once
  (#1780).

### Changed

- The package's PyPI `Homepage` link now points to the STM product page
  (`https://memtomem.com/stm/`) instead of the GitHub repository, and the
  README, which is also the PyPI description, opens with links to the product
  page, its Korean version, the interactive preview and the documentation.
  Documentation only. (#1787)

### Fixed

- `mms hook` no longer replaces Bash output that Claude Code has already saved
  to a file (`persistedOutputPath` in the tool response). The model gets Claude
  Code's preview and the file's path for such a result whatever the hook
  returns, so `mms stats` counted a saving that never happened. It needs the
  opt-in output replacement and a saved output STM would still have replaced,
  for example with `bashOutputMaxChars` at 20,000 (#1790).
  **Behavior change**: such a call is recorded with the new status
  `host_persisted` and no saving, and the preview no longer starts with STM's
  `⟦stm-compressed⟧` marker. Saved output that STM already declined to replace
  as `retention_guard` or `budget_too_small` is now counted as
  `host_persisted`.
- `mms import --help` states the `--from` default once. The help text no
  longer repeats `(default: all)` before Click's own `[default: all]`
  (#1780, issue #1746).
  **Behavior change**: `mms import --help` now prints `Host config to scan.
  [default: all]` for `--from`; the option and its default are unchanged.
- `mms stats` no longer ends in a traceback on Python 3.12 when the metrics
  DB path cannot be resolved, for example when `~/.memtomem` is a symlink to
  itself. The compression and cache readers report such a path in their
  `error` field, as the progressive and surfacing readers already did
  (#1781, issue #1718).
  **Behavior change**: on every Python version, `mms stats --json` now sets
  `compression.error` and `cache.error` for a metrics DB path the OS cannot
  examine, where 3.13+ reported no error; the text output prints
  `unreadable: <error>` under Proxy / Cache.
- The Toolgraph policy gateway guide works from no STM setup: its
  prerequisites no longer ask for a clean `mms doctor` before any config
  exists (`mms add` in step 1 creates the file), step 1 uses the prefix
  `policy` instead of `demo`, which `mms init --demo` already takes, and the
  guide says to register STM with the MCP client before the first restart.
  Documentation only. (#1782, issue #1684)
- With caching disabled for a tool (resolved TTL `0` or less), a call
  cancelled while it awaits the upstream or a pipeline stage now deletes the
  response-cache row an earlier positive TTL left for the same call, as a
  failed call already did (#1784, issue #1772). Before, cancellation skipped
  that delete, so the stale row could answer again once the TTL was made
  positive. The cancellation still propagates unchanged.
  **Behavior change**: with caching disabled for the tool, a cancelled call
  removes the earlier row, which then no longer answers once the TTL is made
  positive. Positive-TTL behavior is unchanged.
- With caching disabled for a tool (resolved TTL `0` or less), a call that
  `stop()` overtakes now still deletes the response-cache row an earlier
  positive TTL left for the same call (#1785, issue #1773). The call fixes the
  disabled-cache decision and the cache key before it first waits; before,
  the delete resolved them again after `stop()` had cleared the connections,
  so a per-tool or per-server `cache_ttl_seconds: 0` fell back to a positive
  global TTL and nothing was deleted, and under a global `0` the delete
  targeted a key no row is stored under.
  **Behavior change**: such a call removes the earlier row, which then no
  longer answers after a restart once the TTL is made positive. Positive-TTL
  behavior is unchanged.
- The native hooks guide points to Claude Code's `bashOutputMaxChars` setting
  before STM's opt-in Bash output replacement, because the setting keeps the
  full output in a file the model can read, and says how the two interact.
  Documentation only. (#1789)

## [0.8.1] — 2026-12-13

### Upgrade notes

- **Four retry and breaker fields no longer accept `inf`.** An upstream's
  `reconnect_delay_seconds`, `max_reconnect_delay_seconds` and
  `circuit_reset_seconds` must be finite, and a proxy config that sets one to
  `inf` is handled like any other invalid config (a partial env override of
  such an upstream can stop startup); an `inf` env value of any of
  them, or of the environment-only `surfacing.circuit_reset_seconds`, stops
  the MCP server from starting (#1736). The entry gives a finite replacement
  for each use.
- **The response cache is emptied once.** Its key schema moves from v9 to v11
  (#1675, #1757), so the first successful open after the upgrade discards the
  rows 0.8.0 cached; metrics and feedback are kept.
- **Some responses reach the client in a different shape.** On `legacy`
  delivery, a text-only response whose blocks are the SDK's own text blocks,
  without retained extra fields, sharing the same annotations, with no block `_meta` and no
  `structuredContent` or result-level `_meta`, now goes through the normal
  pipeline as one annotated block (#1675, #1700). When compression shortens
  the text of a tool using the Python MCP SDK's default string output,
  `structuredContent.result` can now hold the compressed text instead of the
  upstream text, and such a response is no longer cached; the entry lists the
  conditions, and `compression: none` keeps the upstream text (#1757). A
  custom surfacing engine that returns a plain `str` no longer has its memory
  text split out of an annotated upstream block; return a `SurfacedText` to
  keep the split (#1762).
- **Surfacing queries built by heuristic extraction can differ.** A
  free-text argument is cut at its earliest sentence end when that sentence
  alone meets `min_query_tokens` (#1760), and a Windows path argument without
  a space is split into its words (#1758); what a query retrieves, and for
  some path arguments whether a query is made or flagged, can change; a
  query the privacy check flags keeps its earlier form and is still skipped.
- **More config paths are refused instead of being followed, created or
  waited on.** In the `mms` commands that resolve the proxy config path
  themselves, a path the OS cannot examine (#1707) or whose `..` it cannot
  step through (#1738) now ends in `config_unreadable` with exit 1, where
  `status`, `list` and `health` could exit 0 with `config_not_found` (`doctor`
  fails its `config_file` check and `stats` reports the config as `invalid`;
  `mms config validate` still reports a `..` after a missing component as a
  missing file). Commands that write the proxy config refuse a path that is
  one of the Claude Code config files STM can identify
  (`config_path_is_claude_config`; #1724). Claude registration now checks
  whether its target is the proxy config, and refuses when STM cannot tell
  which file Claude Code reads; `eject --json` reports a target that is the
  proxy config as a `plan` row `error`, dry runs included, and a malformed or
  unresolvable `--to` as `invalid_target` with exit 2 (#1712). A fresh
  `mms init` that finds, right before it saves, that `--config` now resolves
  elsewhere or that a file has appeared there saves nothing and exits 1
  (#1744). An interactive fresh `init` whose `--config` is `./.mcp.json` asks
  for the client before it saves (#1732). `mms prune` lists a row whose writer
  would edit the proxy config as `(manual)`; the entry says when a run with
  only such rows now exits 0 (#1729). An MCP client entry whose `type` is a
  truthy non-string is skipped with a note in the discovery of `init`,
  `add --from-clients` and `prune`, and refused by `eject` (#1752).
- **Non-regular files fail instead of blocking.** A FIFO at the prune backup
  log (#1740), at the proxy config path in the CLI's reads (#1755), at an
  `eject` target, or at a host target replaced after planning (#1721, #1725)
  now fails the command or row, and a directory there reports the same
  message text. At startup, a FIFO or
  device at the config path contributes nothing to an env override's
  completion, so fields the environment omits take their defaults or fail
  validation (#1683). A lock file path that is not a regular file is refused
  on every OS, including Linux, where a FIFO lock file used to work (#1694).
- **Host sync and listing keep going where they aborted or deleted.**
  `mms host sync --apply` keeps the entries of a host config it cannot read
  or whose server collection is not an object, and `mms import` prints a
  `not inspected` note for it; a Codex user config whose servers or
  current-directory trust entry are malformed contributes no entries (#1697,
  #1701). `mms host status` and `sync` skip an entry holding a lone surrogate
  and report its registry match as `not_inspected` (#1677), and `mms list`
  prints a config whose `origin.original` is nested very deeply (#1706).
- **Shutdown and LTM waits are bounded.** When the LTM owner task is
  cancelled before its first step, a waiting `start()` raises `LTM adapter
  owner task stopped` and a search waiting on that start returns
  `no_session` (#1754); `stop()` returns within 7s while a cancelled owner
  still unwinds, and searches after it begins get `no_session` (#1708); a
  caller of an upstream close or setup gets the owner's or unwind's outcome
  instead of a stale `CancelledError` (#1737); a hot reload that finds the
  file gone keeps the previous config (#1687). A timed-out or interrupted
  `claude` / `codex` CLI call now also kills the CLI's process group on POSIX
  where that is safe (#1710).
- **Some stores and logs behave differently on edge cases.** With caching
  disabled for a tool, a call whose index or extraction step failed now
  removes the response-cache row an earlier positive TTL left (#1774). A
  selection-log writer no longer rotates a log another writer just rotated
  while it is still below `max_bytes` (#1690), and rotation leaves a non-regular file at the log path in place,
  counting the event as a write error (#1682). A config change between the
  startup load and the reload loader's start is now detected by the first
  read (#1688), and a load whose opened file's state differs from the path's
  is read again (#1711); settings read only at startup keep their values.
- **Log, health and help output changes.** On the event loops STM runs,
  reports that reach asyncio's exception handler move to the
  `memtomem_stm.utils.loop_exceptions` logger, without the task `repr()`,
  traceback or message (#1679). The feedback-store close at teardown runs on
  a dedicated thread instead of the event loop, and its failures are logged
  as summary lines without a traceback (#1705); a close failure that is not
  an `Exception` no longer cuts the daemon's teardown short (#1734); failures
  of abandoned feedback-store writes are logged without their message
  (#1696). `stm_proxy_health` words its
  startup-load warning as a fact about startup (#1709). `mms gateway status`
  adds a provenance line and, under `--json`, `provenance_warnings` in enabled
  bundle mode with a regular file at the bundle path (#1735); `mms add
  --help` ends with examples (#1750).

### Added

- `mms gateway status` now reports the Toolgraph bundle provenance advisory
  that until now appeared only in the server log (#1735, issue #707): signs
  that a user other than the one running it (or root) could substitute the
  bundle, as the command sees the path. Some findings are conservative. It is
  advisory and leaves `valid` unchanged; the check covers POSIX owner and mode
  bits only and does not run on Windows.
  **Behavior change**: in enabled bundle mode (`toolgraph.enabled` true and
  `toolgraph.source` `bundle`) with a regular file at the bundle path,
  `status --json` gains a `provenance_warnings` key (a list, or `null` on
  Windows) and the text output gains a `provenance (this path, now):` line;
  otherwise neither appears.

### Changed

- `mms add --help` now ends with an `Examples:` block covering stdio,
  validated stdio, `streamable_http`, `--import`, `--import --all --json`, and
  `mms list`, plus a note on which config file `mms add` writes versus
  `mms import --apply` (#1750, issue #1747).
  **Behavior change**: `mms add --help` output is longer; the command's
  options and behavior are unchanged.
- A response with two or more text blocks that all carry the same
  `annotations` and no block `_meta` is now joined and handled as one
  annotated block (#1675, #1700, issue #1120), when the response is text-only
  and not an error (an `isError` result keeps its envelope), the blocks are the
  MCP SDK's own `TextContent` with its own `Annotations` (not a subclass, and
  without retained extra fields), the tool is on `delivery_format: "legacy"`,
  and the result has no `structuredContent` or result-level `_meta`. Only
  `audience`, `priority` and `lastModified` may be present, equal in type and
  value after MCP SDK validation (the order of `audience` entries counts; the
  order of keys does not). The merged block
  keeps the shared annotations through compression and cache
  replay, and continuations repeat them within the metadata size limit that
  applies to a single annotated block; the index notice, and surfaced
  memories from an engine that reports their boundaries (a `SurfacedText`, as
  the built-in engine does; see the #1762 entry), stay in plain blocks of their
  own, as for a single annotated block (#1666).
  **Behavior change**: such a response no longer takes the block-preserving
  path. It enters the normal pipeline under its existing rules (compression,
  surfacing, indexing, extraction and caching as configured and eligible; a
  response carrying a live continuation key stays uncached), its blocks are no
  longer cleaned one by one, and its `proxy_metrics` row records the normal
  path's strategy label instead of `none→metadata_bypass`, so the auto-tuner
  now counts it. Any other annotated multi-block response is unchanged. A
  structured read of such a legacy key (`stm_proxy_read_more` or
  `stm_proxy_select_chunks` with `response_format: "structured"`) counts the
  annotations against the frame budget and can return `budget_exceeded`, as
  for a single annotated block; a legacy read returns the text. The response
  cache key schema moved to v10 for this change, and the #1757 entry below
  moves it to v11: rows cached by 0.8.0 (schema v9) are purged once on the
  first successful open after the upgrade. See
  [Annotated text-block boundaries](docs/caching.md#annotated-text-block-boundaries).
- An upstream's `reconnect_delay_seconds`, `max_reconnect_delay_seconds` and
  `circuit_reset_seconds`, and `surfacing.circuit_reset_seconds`, must now be
  finite, as the deadline fields are since #1601 (#1736, issue #1602).
  `reconnect_delay_seconds: inf` made a retrying call wait out its
  `overall_deadline_seconds` without another attempt, a cap of `inf` retried
  as any cap at or above that deadline does, and a `circuit_reset_seconds` of
  `inf` kept a tripped breaker from ever probing again on a timer.
  **Behavior change**: `inf` is refused for these four fields and `nan` and
  `-inf`, already refused, now report `finite_number`. The three upstream
  fields live in `stm_proxy.json` (where `inf` is written `Infinity`) or its
  `MEMTOMEM_STM_PROXY__*` overrides; `surfacing.circuit_reset_seconds` is set
  only through the environment (a `surfacing` block in `stm_proxy.json` is
  ignored). For an upstream field, the config is handled like any other
  invalid one, and `mms config validate` checks the file as written and
  fails on it. When the
  config with `MEMTOMEM_STM_PROXY__*` overrides applied still carries it, the
  file is not loaded: an upstream it alone defines is not started, while one
  that env overrides also name can still start, completed from its own file
  entry when that entry is valid (an entry carrying `inf` is not, so an
  override that leaves a required field such as `prefix` to the file stops
  startup) and when something other than the rejected file enables the
  proxy, such as `MEMTOMEM_STM_PROXY__ENABLED=true` (an `enabled: true` that
  only the file sets is not applied, so no upstream starts); a hot reload
  keeps the previous config, and
  `mms tune` fails. A finite env override of the field makes the file load
  again. An `inf` env value of any of the four stops the MCP server from
  starting, and in `MEMTOMEM_STM_SURFACING__CIRCUIT_RESET_SECONDS` also the
  daemon; with that variable at `inf`, the hook passes tool output through
  unchanged. Replacements: for a cap
  of `inf`, keep `reconnect_delay_seconds` and set the cap to at least
  `max(reconnect_delay_seconds, overall_deadline_seconds)`; for both delays
  `inf`, set both to `overall_deadline_seconds`; `max_retries: 0` instead
  fails a call at its first retryable error. The "never probe again" breaker
  is gone, and a large finite reset such as `1e9` approximates it.
  `surfacing.cooldown_seconds`, `cache_ttl_seconds` and `dedup_ttl_seconds`
  keep accepting `inf`, now documented as "no age limit" in
  [Surfacing configuration](docs/surfacing.md).
- A proxy config path the OS cannot examine (a symlink loop, or a component
  under a directory without search permission) is now reported as unreadable
  by every `mms` command that resolves the path itself (#1707, issue #1654),
  as the server's config load and `mms config validate` have done since 0.8.0
  (#1647). These commands called `resolve()` and `exists()` on the path
  outside any handler.
  **Behavior change**: on Python 3.12 a symlink loop ended `status`, `list`,
  `health`, `stats`, `tune`, `prune`, `eject`, `register` and `doctor` in a
  `RuntimeError` traceback; on Python 3.13 and later these commands reported
  the file as not found, and `add` went on to try to create it. They now exit
  through the existing `config_unreadable` failure (the `--json` document for
  `status`, `list`, `health`, `gateway status`, `gateway explain`, `tune`,
  `prune`, `remove`, `eject` and `add`, and the setup document of `init` and
  `register`; `project route` follows in the entry below); `doctor` fails its
  `config_file` check and `stats` reports the config as `invalid`. A path the
  OS can examine reads and writes the same file as before.
- A config path with a `..` that the OS cannot step through is now
  unreadable in the `mms` commands that examine the proxy config file
  themselves (#1738, issue #1719). Such a `..` follows a missing component or a
  file, or sits in the target of a dangling symlink, as in
  `nope/../proxy.json` with `nope` absent. (A `..` after a directory without
  search permission is refused by the entry above.) The
  server reads a `..` after a missing component as a missing file, while these
  commands dropped the `..` the way `resolve()` does and used the file next to
  it. **Behavior change**:
  - `add`, `remove`, `prune`, `eject`, `tune`, `surfacing`, `gateway mode`,
    `project route`, `init` and `register` now fail with `Failed to read
    <path>` and exit 1, naming the path as given, made absolute but not
    resolved.
    - With `--json`, `add`, `remove`, `prune`, `eject`, `tune`, `status`,
      `list`, `health`, `gateway status`, `gateway explain` and
      `project route` emit `config_unreadable` with that `path`. `init` and
      `register` emit it in their setup document's `config_path`.
    - Before, the commands that write the config, apart from `tune`, wrote
      that sibling, and `init` created it when it was absent; `tune` read the
      sibling and then stopped with `config_not_found` before applying
      anything.
  - `status`, `list` and `health` report the same failure and exit 1, instead
    of output built from the sibling or a `config_not_found` that named the
    sibling with exit 0. `gateway status` and `gateway explain` report it too, where
    they checked the sibling but described the config read from the path as
    given.
  - `doctor` fails its `config_file` check where it passed on the sibling,
    and `stats` reports the config as `invalid` where it reported `missing`
    because no sibling existed (with one, it already said `invalid`).
  - `init --resume` with such a path no longer counts as resuming a named
    file, so a rejected `MEMTOMEM_STM_PROXY` block refuses it (#1596).
  - `project route` now examines the path before it resolves it, on every
    platform, so an unknown `~user` in `--config` is reported as
    `config_unreadable` where the command ended in a traceback (an empty
    stdout under `--json`).
  - Unchanged: `mms config validate` still reports a `..` after a missing
    component as a missing file, as the server reads it. Apart from
    `project route` above, nothing changes on Windows, where Win32 steps
    through `..` lexically, as `resolve()` does; extended-length (`\\?\`)
    paths, which skip that step, are not examined.
- When the upstream text block carries metadata, the proxy now places the
  surfaced memories where the surfacing engine reports them with its result,
  instead of matching the response text at the end `injection_mode` names
  (#1762, issue #1669). The built-in formatter returns a `SurfacedText`
  (`memtomem_stm.surfacing.surfaced_text`) whose value is the same text as
  before and whose `before` / `after` parts are the memory block; the built-in
  engine's output and block layout are unchanged.
  **Behavior change**: a custom surfacing engine that returns a plain `str` no
  longer has its memory text split out of an annotated upstream block, even
  when the text follows the formatter's layout; the whole text stays in the
  upstream block. Return a `SurfacedText` built around the response to keep
  the split.

### Fixed

- With caching disabled for a tool (resolved cache TTL `0` or less), a call
  whose auto-index or extraction step failed, or whose background step had not
  finished, now deletes the response-cache row an earlier positive TTL left
  for the same call (#1774, issue #1767). Before, that path skipped the delete that
  #541 added for responses the cache does not store, so the stale row could
  answer again once the TTL was made positive. Under a positive TTL nothing
  changes: such a response is still not stored and an existing row is kept.
  **Behavior change**: with caching disabled for the tool, such a call removes
  the earlier row, which then no longer answers once the TTL is made
  positive.
- On `legacy` delivery, when compression shortens the text of a tool using the
  Python MCP SDK's default string output, the response no longer carries the
  full upstream body in `structuredContent` beside the compressed text
  (#1757, issue #1756). The SDK gives a tool annotated `-> str` a
  `structuredContent` of `{"result": <the text>}` and a matching
  `outputSchema`. STM now puts the compressed upstream text in that `result`,
  without surfaced memories or the index notice. The wrapper is kept because
  a client that validates against the advertised schema rejects a result
  without it. Only that exact shape and schema is rewritten, and only for a
  client-visible tool name that no listing the running proxy installed gave
  another schema or no `outputSchema`, because a client may validate against
  an older listing; once more than 4,096 tool names have been listed that
  way, the rewrite is off for every tool until the proxy restarts. Any other
  `structuredContent` is forwarded as before
  ([rule](docs/compression.md#the-sdks-text-copy-in-structuredcontent)).
  Not changed: on `delivery_format: "structured"` such a response still takes
  the preservation path, with `structuredContent` changed only by the existing
  lone-surrogate escaping.
  **Behavior change**: for such a tool, `structuredContent.result` holds the
  compressed text instead of the upstream text, and a response carrying the
  SDK's copy of a text that compression shortened is not stored in the
  response cache, whether the copy was rewritten or kept. The response cache
  schema moves to v11,
  so the first successful response-cache open after upgrading discards
  response-cache rows (metrics and feedback are kept). A tool whose client needs the upstream text in
  `result` keeps it with `compression: none`, which turns the rewrite off
  (lone surrogates in `structuredContent` are still escaped, as before).

- During heuristic query extraction (no template, no `_context_query`), the
  surfacing query now keeps the earliest sentence of a free-text argument or
  a native tool's `description` (#1760, issue #1749). The cut tried `. ` before
  `! ` and `? `, so a later `. ` won over an earlier `!` or `?`. The earliest
  sentence end is now the cut when that sentence alone has at least
  `min_query_tokens` whitespace-separated tokens; otherwise the earlier cut is
  kept. The cut's `"\n"` delimiter, which could never match, is gone.
  **Behavior change**: such query text is shorter (`Run the tests! Then
  deploy it. Done.` → `Run the tests!`, was `Run the tests! Then deploy it.`).
  The cut alone changes no call's eligibility: extraction returns a query for
  exactly the same calls as with the earlier cut (the Windows path change
  below does change eligibility for some path arguments), and a call
  the sensitive-query check refused before is still refused. What the shorter
  text retrieves, and how the relevance gate's cooldown compares it with
  recent queries, can differ.

- The surfacing query built from a proxied tool's Windows path argument now
  holds the path's words: `C:\src\auth\jwt_handler.py` gives
  `src auth jwt handler py`, as `/src/auth/jwt_handler.py` always did, where
  it used to give `C:\src\auth\jwt handler py` (#1758, issue #1748). This
  applies only to arguments the extractor reads as paths, those named `path`,
  `file`, `filepath`, `file_path` or `filename`; a Windows path under any other
  name, such as `location`, takes the free-text branch as before. The path
  tokenizer now splits on `\` and drops a leading drive prefix followed by a
  separator (`C:\`, `C:/`). A query that the privacy check flags today is
  returned unchanged, so it is still skipped as `sensitive_query`, even where
  the split form alone would not be flagged. Together with the earliest
  sentence cut above, the query is also checked with the earlier cut, the
  earlier path form, or both, so a call that either change alone would leave
  refused is still refused.
  **Behavior change**: the query for such an argument can differ, and with
  it whether a query is made or flagged. With `read_file` and the default
  `min_query_tokens`, `C:\a\b` no longer yields a query (single-character
  segments are dropped); a split path can clear the floor without the
  tool-name padding; `C:\BEGIN\RSA\PRIVATE\KEY.txt` is now flagged and
  skipped. The path tokenizer also splits a POSIX filename on a literal `\`:
  `/src/a\b` contributes only `src` to the query (a path with a space still
  takes the free-text branch and keeps its `\`).

- A memory search or LTM start no longer waits indefinitely when the LTM
  adapter's owner task is cancelled before it first runs, for example by a
  signalled shutdown that cancels the server's tasks (#1754, issue #1720). The
  requests queued for that owner now fail with `LTM adapter owner task
  stopped`, whether or not `stop()` or another request follows; a replacement
  owner no longer runs them. A lazy start failed this way does not use up the
  adapter's one lazy start attempt, so the next search can still connect.
  **Behavior change**: in that case a `start()` caller that is still waiting
  now raises that error, and a search waiting on that start, or on a
  reconnect it began before its first LTM call, returns `no_session`, instead
  of waiting until its caller's timeout. A caller that the shutdown cancels
  directly still gets the cancellation.

- Discovery of servers already registered in MCP clients (`mms init`,
  `mms add --from-clients`, `mms prune`) no longer crashes with an
  `AttributeError` traceback when a scanned entry has a truthy `type` that is
  not a string, such as `"type": 1` or `"type": true` (#1752, issue #1267). That
  entry is now skipped with a `Note:` on stderr naming it, and the other
  entries are scanned as usual. A `type` that is omitted, `null`, `0`,
  `false`, `""`, `[]` or `{}` still reads as no type, as before. `mms eject`
  crashed the same way when the server's saved `origin.original` or the
  target's same-name entry carried such a `type`; it now refuses that server,
  even with `--force`, and keeps it in the proxy config.
  **Behavior change**: discovery prints a `Note:` on stderr for such an entry
  where it ended in a traceback, and `mms eject` reports such a server as a
  plan error, dry runs included; a dry run, a plan of only such errors, or a
  completed run that contains one exits 1.

- A fresh `mms init` now checks `--config` again right before it saves, after
  the prompts and the validation probe that come before the save (#1744,
  issue #1733). It used to check the path only at the start, so a `--config`
  symlink retargeted while such a prompt was open had the save follow it, and
  a file created at the path in that time, an upstream probe's own included,
  was replaced with exit 0. With `--prune-originals`, the write that records
  the prune in the proxy config now goes to the path `init` resolved for the
  save, so a `--config` symlink retargeted after the save no longer redirects
  it; a change to the saved file itself is not detected. Under `--json`, the result document no longer reads a FIFO at the
  path with a plain read, which blocked.
  **Behavior change**: when `--config` now resolves elsewhere (a retargeted
  or removed symlink, or a resolved path that differs only in letter case)
  or a file has appeared there, `init` saves and registers nothing, leaves
  that file as it is, and exits 1 (under `--json`: `setup_failed`, or
  `config_unreadable` when the path can no longer be examined). The path can
  still change between this check and the write.
- The prune backup log append no longer blocks forever when
  `~/.memtomem/pruned_upstreams.json` is a FIFO with no writer (#1740, issue
  #1728).
  `mms prune` and import-time `--prune` read the log before a host delete with
  a plain read, which waited for a writer that never came. The read now refuses
  anything but a regular file, so the row fails and its host entry is kept, as
  for any other unreadable log.
  **Behavior change**: a FIFO at the log, with or without a writer, now fails
  the row with `backup log <path> is unreadable ([Errno 22] not a regular
  file) — move it aside and retry`. A directory there is still refused, and now
  reports that same text; on macOS the reason in the parentheses was
  `[Errno 21] Is a directory: '<path>'`.
- A FIFO with no writer at the proxy config path no longer blocks the CLI's
  config read (the shared read of commands such as `mms list`, `status` and
  `prune`, `mms tune`'s own read and `mms project route --apply`'s backup
  read) or `mms doctor`'s config JSON
  check, and a FIFO at `.mcp.json` no longer blocks the "Kept existing
  registration" refresh hint (#1755, issue #1753). These three reads used a plain
  read, which waited for a writer that never came; they now refuse anything
  but a regular file, as the server's own config load does.
  **Behavior change**: a FIFO, device or directory that reaches the config
  read fails the command with `Failed to read <path>: OSError` (under
  `--json`: `config_unreadable`); a command that rejects the path earlier
  through its own checks is unchanged. One that reaches `mms doctor`'s check
  fails `config JSON` with `cannot read file: OSError`, and doctor exits 1.
  For a directory only the type in these messages changes (on macOS it was
  `IsADirectoryError`); the exit and the `config_unreadable` code are as
  before. A non-regular `.mcp.json` gives no refresh hint.
- An interactive fresh `mms init` (no `--client` or `--mcp`) whose `--config`
  is already `./.mcp.json` — the same path, or one existing file — now asks
  which client to register before it saves the proxy config, and choosing
  "Generate .mcp.json" while that still holds is refused before `init` writes
  either file, so a plain rerun is not met by a config `init` itself saved
  (#1732, issue #1714).
  The prompt comes after the validate confirm and the probe, so scripted
  answers are read in the same order as before; "Saving config anyway" after
  a failed probe is printed only once the choice lets the save go ahead. When
  `./.mcp.json` is not proven to be the proxy config (including an alias only
  a save could reveal), and under `--json`, nothing changes.
  **Behavior change**: for an interactive fresh `init` with no preselected
  client whose `--config` is proven to be `./.mcp.json`, the client prompt
  now comes before the save, and choosing "Generate .mcp.json" (or stdin ending at that prompt)
  leaves no proxy config where 0.8.0 had already saved one.
- `mms prune` and import-time `--prune` no longer plan a row whose writer
  would edit the proxy config (#1729, issue #1715). In 0.8.0 a Claude Desktop
  config that is the file `--config` names was listed as a removal by
  `--dry-run` and the confirm prompt, and the real run then refused it as a
  failed row; a project `.mcp.json` that is that file had no such check, and
  the run removed the entry from it with `claude mcp remove` (the #1712 entry
  below refuses that write). Such a row, one for which STM cannot tell, and a project
  `.mcp.json` row with an unreadable current directory are now listed as
  `(manual)` (in `manual` under `--json`) with the step to take, decided once
  when the plan is made: a host config retargeted afterwards does not change
  it. A file the writer's own checks find to be the proxy config after
  planning is still refused, as a failed row. **Behavior change**: such a row
  is no longer in `planned` or `failed`; standalone `prune` lists it as
  `(manual)` above its plain "Remove from source(s)?" confirmation, and only
  the post-import confirmation prompt marks it `(manual, not removed)`. A
  standalone `prune` whose rows are all of this kind exits 0
  with `ok: true`, where a Claude Desktop row exited 1 after
  consent, and in text
  mode asks no confirmation (`--json` still needs `--yes` or `--dry-run`); a
  run mixing one with writable rows exits 0 when those succeed. The #1724
  exception below still applies. An import whose only prunable rows are of
  this kind prints the "still registered" note instead of the "could not
  remove" warning (an import under `--json` prints no such note), and `add`
  and `init` exit codes do not change. The `(manual)` heading
  now reads "mms leaves these registrations in place; the
  step for each:", a held row there is named with its server and source, and a
  run with nothing to remove says to follow the step for each `(manual)` row.
  When the proxy config is one of Claude Code's own config files, a real
  `prune` with such a row is now refused as a whole with
  `config_path_is_claude_config` (the #1724 entry below; in 0.8.0 a Claude Code
  row could reach `claude mcp remove`), and `--dry-run` lists the row as
  manual instead of planned.

- `mms eject` and `mms prune` no longer block forever when their host target
  is replaced by a FIFO after planning (#1725, issue #1722). The `.mcp.json` and
  Claude Desktop writer that `eject` uses, and the Claude Desktop remover
  that `prune` and `--prune` use, read the target with a plain read, which
  waits for a writer that never comes; a FIFO swapped in while the
  confirmation prompt waited reached them. Both now refuse anything but a
  regular file and report the write as failed; `eject` keeps the STM entry.
  **Behavior change**: when either writer reads a target replaced after
  planning, a FIFO there now fails the write with `read error: [Errno 22] not
  a regular file` instead of blocking, and a directory there reports that same
  text, where it was `read error: [Errno 21] Is a directory: '<path>'` on
  macOS; the failure row's manual hint still names the target file. A FIFO
  already there during `eject` planning gets the `cannot read target config`
  refusal of the #1721 entry below, and a Claude Desktop config that discovery cannot
  read produces no `prune` row.
- A proxy-config write to a file Claude Code reads its config from is now
  refused (#1724, issue #1716). `--config` could name Claude Code's
  `.claude.json`, `.claude-custom-oauth.json` or legacy `.config.json`;
  `mms init --client claude --config ~/.claude/.config.json` created the
  file, which Claude Code then takes as its legacy config, and went on to the
  Claude registration, and `mms add` wrote it with exit 0. Every command
  that writes the proxy config now refuses a path that is one of the Claude
  Code config files STM can identify before that write and before any validation probe,
  host change in `prune` or `eject`, prune backup-log entry, or `tune
  --apply` / `project route --apply` backup slot (`--json` code
  `config_path_is_claude_config`). The comparison is the one the host-write
  refusals use, so symlinks and hard links count, and a case it cannot decide
  is refused. A candidate STM cannot identify, as with an unusable
  `CLAUDE_CONFIG_DIR`, is not checked.
  **Behavior change**: a command that accepted such a `--config` now refuses
  to write it, including Claude Code's existing `~/.claude.json` used as the
  proxy config; move the proxy config to another path. A fresh `init` whose
  `--config` names such a file that does not exist yet now reports
  `config_path_is_claude_config` before it writes anything; when the file
  exists, `init` stops at its existing-config check, as in 0.8.0.
- `mms eject` no longer blocks forever reading a target host config that is
  a FIFO (#1721, issue #1703). The no-clobber pre-check and the verify after the
  host write, which read Claude Code's config, the Claude Desktop config or
  the recorded `.mcp.json`, previously used a plain read, which waits for a
  writer that never comes. Both reads now refuse anything but a regular
  file: the pre-check before any host write, the verify before the STM entry
  is removed.
  **Behavior change**: a FIFO encountered by either check now fails with
  `cannot read target config <path> (OSError); fix it before ejecting`
  instead of waiting; a directory at the target is reported as `(OSError)`,
  where it was `(IsADirectoryError)` on macOS.
- Stopping the LTM adapter no longer waits without limit for an owner task
  that keeps unwinding after it is cancelled (#1708, issue #1612). `stop()` waited
  5s, cancelled the owner, and then waited for it to finish however long
  that took, so an MCP client exit that kept joining after the cancel held
  the shutdown, and the daemon's leaked-child sweep after it, until the
  teardown watchdog fired. That covered a start rolled back by the cancel
  and, since #1610, the in-task close of an owner cancelled by a signalled
  shutdown. `stop()` now waits at most 2s more after cancelling the owner;
  an owner still unwinding then keeps its contexts and finishes on its own,
  in its own task. Once `stop()` has begun, the owner starts no new
  transport and publishes no session (a start that completes afterwards
  rolls itself back), and a close that fails ends the owner rather than
  leaving it waiting for work.
  **Behavior change**: `stop()` returns within 7s while a cancelled owner is
  still unwinding; the daemon then attempts to terminate the children present
  both before and after `stop()`. From the moment `stop()` begins, new
  searches get `no_session`, without the `Lazy MCP adapter start failed`
  warning that a search after `stop()` used to log; one already holding the
  session keeps it until the close.
- The feedback store's close at teardown now runs at most once, and its
  failure is reported (#1705, issue #1695). A close still running when
  teardown's wait ran out, or one that raised `TimeoutError` itself, was run a
  second time on a background thread. A teardown whose task was cancelled left
  a later close failure unretrieved, and on Python 3.14 a late failure reached
  the event loop's exception handler — also for an abandoned feedback-store
  write, which the #1696 entry left open. Two overlapping teardowns could drop
  each other's queued close and leave the store open, or retire a worker that a
  later write had started. The close now runs on one dedicated thread while it
  holds a slot on the worker: once that slot is reached, the close comes after
  the writes queued before it on that worker and before those queued after it.
  When teardown gives up waiting, the queue is dropped as before and the close
  goes ahead behind the write in flight. A failure that is an `Exception` is
  raised to the teardown when the close finishes in time, and both teardown
  paths now log it as a summary instead of a traceback; otherwise it is logged
  once as a summary. Not covered: if the host stops its event loop for good
  before the teardown resumes, a failure is logged only when the loop was
  already closed as the close finished.
  **Behavior change**: the close never runs on the event loop any more — a
  process that wrote nothing to the store now starts the feedback-I/O thread
  once at teardown to close it — and its failure log lines read `Feedback store
  close failed: <summary>`, `Failed to close feedback_tracker: <summary>` and
  `tracker close failed: <summary>`, without a traceback.
- A feedback-store close at teardown that fails in time with a
  `BaseException` that is not an `Exception` — a group that mixes a
  cancellation with a real failure, for one — no longer cuts the teardown
  short (#1734, issue #1713). It was raised to both teardown paths, which catch only
  `Exception`: it escaped them unlogged as a summary, and the daemon skipped
  stopping its LTM adapter and removing its handshake file. It came from the
  close's own thread, not from a cancellation of the teardown, so it is now
  logged once as `Feedback store close failed: <summary>` and the teardown
  goes on. A close that fails in time with an `Exception` is still raised to
  the teardown, and a cancellation of the teardown while it waits for the
  close still propagates.
  **Behavior change**: such a failure is logged as that summary line, and the
  daemon goes on to stop its LTM adapter and remove its handshake file.
- A host write the `claude` CLI makes is now refused when its file is the
  proxy config, as the writes STM makes itself have been since 0.8.0 (#1712,
  issue #1648). `prune` (also `add --from-clients --prune` and `init
  --prune-originals`) ran `claude mcp remove` on a Claude Code user, project
  or `.mcp.json` row whose file was the proxy config, and Claude registration
  (`init`, `init --resume` and `register` with `--client claude`) ran `claude
  mcp add`, which writes Claude Code's global config, without asking whether
  that was the proxy config. Three orderings are fixed with it: a fresh `init`
  whose `--client`/`--mcp` registration target is already the proxy config
  (the same path, or one existing file), or whose Claude Code config STM
  cannot name, now refuses before it saves the proxy config, so a plain rerun
  is not met by "config already exists" — an alias only a save could reveal (a
  case variant of a file not yet made), and a refusal that depends on what
  `claude` answers (a failed add's fallback, a replacement), still come after
  the save; `register --client claude --replace-registration` no longer
  removes the old registration when the `.mcp.json` it falls back to after a
  failed add is the proxy config, and checks Claude Code's config again right
  before its remove and its add; and `eject` refuses such a target when it
  plans, so its message names the proxy config instead of saying to pass
  `--force` or fix that file. An `eject --to` path that cannot be resolved (an
  unknown `~user`, a symlink loop on Python 3.12) is now a usage error instead
  of a traceback, and an empty `--to` is no longer ignored. A removal hint for
  a `.mcp.json` row whose file is the proxy config, or that STM cannot tell
  apart from it, says to give the two separate files and then prune instead
  of printing `claude mcp remove <name> -s project`, and rests on a single
  lookup of the working directory (#1723, issue #1717).
  **Behavior change**: Claude registration now refuses, before it runs `claude
  mcp get`, `remove` or `add`, when STM cannot tell which file Claude Code
  reads its config from (`CLAUDE_CODE_CUSTOM_OAUTH_URL` set, a legacy
  `.config.json`, an unusable `CLAUDE_CONFIG_DIR` or home directory), as
  `prune` and `eject` already do; use `--client json` or register by hand.
  `eject --json` reports a target that is the proxy config at planning time as
  a `plan` row `error` (with the manual step in its text) instead of a
  `failed` row, and dry runs report it too; under `--json` an invalid `--to`
  is now a result document with `"error": "invalid_target"` and exit 2. A
  fresh `init --client auto --json` that fails after the client is resolved
  but before it registers now reports the resolved client in `client`, where
  0.8.0 reported `"auto"`.
- An upstream whose `origin.original` (the host entry an import recorded) is
  nested very deeply no longer ends `mms list` in a traceback, nor the
  server's startup copy of its config for daemon discovery (#1706, issue #1621).
  `original` is free-form, so any depth validates.
  `mms list` and `mms list --json` dumped the validated entries for the table
  and failed with `ValueError: Maximum serialization depth exceeded` and an
  empty stdout, from the config file alone (reproduced at 300 levels; 250
  listed). The server copies its config for daemon discovery before it reads
  the proxy file, and that copy raised `RecursionError` when `original` reached
  the settings build: set in the environment (reproduced at 600 levels and
  deeper), or in the file when the environment overrides another field of that
  server (reproduced at 700 levels), on Python 3.12 and 3.14. The table now
  leaves `original` out, as `--json` already did, and the copy shares the
  `proxy` section, which daemon discovery never reads. The server test for this
  runs the startup with the proxy disabled; a startup that connects upstreams
  was not exercised. Still unguarded: the settings library's own merge of
  a very long variable name with an `_env_file=` argument, and its debug
  logging under `PYDANTIC_SETTINGS_DEBUG=1`, which no `mms` command or the
  server passes or sets.
  **Behavior change**: `mms list` and `mms list --json` print the list for
  such a config where they ended in a traceback with an empty stdout.
- `stm_proxy_health` no longer says the server is "running env/default
  config" after the hot-reload loader has adopted a valid proxy config file
  (#1709, issue #1691). The startup load error is still shown, now as a fact about
  startup: `proxy config file could not be loaded at startup, and no valid
  file has been loaded since: <error>`, or, once a reload has adopted a valid
  file, `...; a valid file has been loaded since, but settings read only at
  startup keep their startup values: <error>`. Health adds no config read of
  its own: with upstreams listed, the line reflects the live config read its
  tool-graph status check already makes; with none, the state the last config
  read left. A file that breaks again after a valid reload is still not
  reported here.
  **Behavior change**: the health warning about the startup load reads as
  quoted above instead of `running env/default config`.
- Two feedback-store failures that nobody awaits are now logged with the
  summary other STM errors show instead of the exception's message (#1696,
  issue #1678). A write the caller stopped waiting for logged its exception's
  message at DEBUG, and a failure callback that raised an `Exception` logged
  its traceback; both are now summary lines on `memtomem_stm.surfacing.store_io`. A store
  close that teardown handed to a background thread, because the worker was
  still busy, let its failure escape to `threading.excepthook`, whose default
  prints the traceback with every message in it to stderr regardless of STM's
  log settings; it is now a WARNING with the summary. A message can quote what
  the failing statement carried. On Python 3.14 a write abandoned on an
  event loop STM does not own could still be reported by that loop's own
  exception handler; the #1705 entry above closes that.
  **Behavior change**: these failures are logged as summary lines on
  `memtomem_stm.surfacing.store_io` without the exception's message or
  traceback, and a background
  close failure no longer reaches `threading.excepthook`.
- A lock file path that holds something other than a regular file (a FIFO, a
  device, a directory) is refused when it is opened, instead of being locked
  or read as held (#1694, issue #1673). On macOS `flock` fails on a FIFO, which every
  caller except the existing-file daemon probe took for a lock someone else
  held: the selection-log writer deferred
  rotation forever without a word, the daemon reported "another daemon already
  owns the lock" and exited, and `mms` writes waited out their timeout.
  **Behavior change**: on every OS, including Linux, where a FIFO lock file
  used to work, such a path now gives "could not open the lock file" for the
  daemon and `lock_failed` for `mms selection feedback`, and an `mms` write
  exits 1 with a message naming `NotARegularFileError` (under `--json`,
  `config_lock_unavailable` or `mms_lock_unavailable`, depending on which lock
  it is); the daemon status and stop probes report it as unknown.
  The selection-log writer keeps appending,
  defers rotation and logs one warning, so the log grows past `max_bytes`
  until the path is replaced; `stm_admin selection_stats` reads without the
  lock, which an older build still rotating through a FIFO lock on Linux can
  race. Replace such a path only after stopping every process that uses it.
- A selection-log writer no longer rotates a log that another writer has just
  rotated while the fresh log is still below its `max_bytes`. The size was read
  before the rotation lock and not again, so with two writers on one log that
  stale decision could rotate the fresh log the other writer had left: with
  `max_backups: 0` that removed a record whose write had already been reported
  as succeeding, and with every backup slot full it evicted the oldest backup a
  rotation early. The size is now read again under the lock (#1690, issue #1681).
  **Behavior change**: such a writer appends to the fresh log instead of
  rotating it.
- A config hot reload that finds the file gone while loading it no longer replaces the running
  config with env/default settings (issue #1653). If the file disappeared between the reload's
  change check and the load's own check that the file exists (a symlink briefly removed, a
  non-atomic replace), the env/default rebuild was cached under the vanished file's state, so
  the same file coming back unchanged was not read again. The previous config is now kept
  (#1687).
  **Behavior change**: in that window the proxy keeps the previous config instead of switching
  to env/default settings.
- `mms host sync --apply` no longer deletes the registry entries imported from a
  Cursor, Codex or Claude Desktop config that exists but cannot be read (#1697, part of
  issue #1680). The scan read such a file as an empty one. It now reports the
  source as not inspected (new reason `host_config_unreadable`) and keeps the
  entry and its baseline, with or without `--force`. This covers a file that is
  not a regular file, does not parse or is not an object, and a server
  collection of the wrong type. A Codex user config whose servers, or trust
  entry for the current directory, cannot be read keeps the project layer's
  entries too. A missing config, and a readable one without the entry, follow
  the existing matching and removal rules. A FIFO at one of these paths no
  longer blocks `mms import` or `mms host`. Nor does a Cursor, Claude Desktop
  or `.mcp.json` FIFO block the discovery in `mms init`,
  `mms add --from-clients` and `mms prune`, and a FIFO `.mcp.json` makes
  `mms init` / `mms register` refuse to write it instead of blocking.
  `~/.claude.json` is covered by the next entry.
  **Behavior change**: `mms import` prints a `not inspected` note for each such
  source, as `mms host scan` does in text and in its JSON `not_inspected`
  list, and a Codex user config that parses but whose servers or trust entry
  for the current directory are malformed no longer contributes the entries it
  holds (neither to the scan nor to the `codex mcp list` comparison).
- `mms host sync --apply` no longer deletes the registry entries imported from
  Claude Code's global config (`~/.claude.json`, user scope or the current
  project's entry) or from `<cwd>/.mcp.json` when that source's `mcpServers` is
  present but not an object (`[]`, a number, `null`), or, for the project
  entry, when `projects` or the entry itself is not one (#1701, issue #1698). The
  scan read such a section as empty. It now reports that one source as not
  inspected, with the existing reasons `unreadable` and `mcp_json_unreadable`,
  and keeps the entry and its baseline, with or without `--force`. An empty
  `mcpServers` object (`{}`) or a missing project entry still counts as
  inspected, so the usual matching and removal rules apply. STM's own read of
  `~/.claude.json` now reports a FIFO there as an unreadable config, as it
  already did a directory, instead of waiting for a writer. Not covered: the
  `claude` CLI that some of these commands run (for example
  `claude plugin list --json`, or `claude mcp get` / `add` in `mms init`) reads
  the same file, and its call times out; the entry for #1710 below covers the
  process that timeout used to leave behind.
  **Behavior change**: `mms import` prints a `not inspected` note for such a
  source, as `mms host scan` does in text and in its JSON `not_inspected`
  list, and the text of those two reasons now also names a malformed server
  section.
- `mms host status` and `mms host sync` no longer abort with an unhandled
  `UnicodeEncodeError` when a host config holds a lone surrogate (such as the
  JSON escape `\ud800`) in an entry's name, `command`, `args` or `env` (#1677, part of
  issue #1349). They skip that entry with the same stderr note as `mms import`,
  which shows the entry's name escaped (so a surrogate in the name appears as
  `\ud800`) and names the field, while command, argument and environment
  values are withheld. A registry entry the scan matches
  to it is reported `not_inspected` (reason `unencodable_entry`, or the skipped
  source's reason when its baseline's own source was skipped) and kept:
  `sync --apply` neither removes it nor re-stamps or backfills its baseline from
  another host. An unregistered name whose first definition is skipped is not
  added from a later host.
  **Behavior change**: such a host config no longer aborts the command; the
  entry is skipped with a stderr note and a matching registry entry is
  reported as `not_inspected` and kept.
- Selection-log rotation checks the file at `selection_telemetry.path` under
  its lock, and moves nothing when it is not a regular file or cannot be
  checked. A FIFO that replaced the log after the size check was renamed into
  the newest backup slot (with `max_backups: 0`, unlinked), a directory could be
  renamed the same way, and the event was then written to a fresh log and
  counted as written; a non-regular file still there at the append is now
  refused and counted as a write error. A symlink to a regular log still
  rotates; one to a missing file is no longer moved, and the append creates its
  target where it can. A file swapped in after the check may still be renamed or
  unlinked (#1682, issue #1673).
  **Behavior change**: a non-regular file at the log path is left in place and
  the event is counted as a write error instead of written.
- A change to the proxy config file after the server's startup load but before
  the hot-reload loader is built is now seen by the first read, as a change
  made after startup is, instead of being ignored until the file changes again
  (#1688, issue #1652). The loader recorded the file's modification time and identity as
  they were when it was built, next to the config loaded earlier, so an edit, a
  symlink retargeted to a file with the same modification time, a file created
  after a start without one, or an invalid file rewritten in that window left
  the server on its startup config. The server now takes the file's state
  before and after the startup load and seeds the loader with the one from
  before the load, or as not loaded when the two differ. Change detection is
  unchanged: a change that leaves both the modification time and the identity
  as they were is not seen; one made and undone within the load itself is
  covered by the entry for #1711 below. A file whose own `config_path` names
  another path keeps the old behavior.
  **Behavior change**: the first config read after startup detects such a
  change and reloads the file, instead of waiting for the next change; as
  with any reload, settings read only at startup keep their startup values.
- A proxy config file that changes while it is being loaded and is back as it
  was by the time the load returns — a symlink retargeted and retargeted back,
  or an edit already made when the file is opened and undone afterwards — no
  longer leaves the server on the content that was read (#1711, issue #1692). Every check
  of the path around such a load described the original file, so the loaded
  config was recorded as current next to content read from the other one — at
  startup and on any hot reload — until the file changed again. The load now
  also takes the state of the file it actually opened, before reading it, and
  a config is recorded as current only when that state and the path's agree;
  otherwise the next read of the config loads the file again, including where
  both targets of a symlink share a modification time. Still not seen: a
  change that the modification time and the identity of the file do not show
  when they are taken — an edit that keeps the modification time, or one made
  after the opened file's state was taken and undone, modification time
  included, before the path is checked again.
  **Behavior change**: when the opened file's state differs from the path's,
  the next config read loads the file again instead of keeping the content
  that was read.
- A failure that reaches asyncio's exception handler is now logged without its
  text on the event loops STM runs: the stdio MCP server's, the daemon's and
  the standalone hook's (#1679, issue #1663). asyncio's own handler put the `repr()` of
  the failed task or future in the log message, and a task's repr ends in
  `exception=<the exception's repr>`. That is how an upstream error's text — a
  URL query, an argument, part of a header — could reach the log even though
  STM's log handlers withhold traceback messages by default (#1086). Python
  3.14's `asyncio.shield` adds a path: a shared operation that fails after its
  waiter stopped waiting is reported there even when STM retrieved the
  failure — for example an LTM start that fails after surfacing's timeout
  already gave up on it. The record now names the
  kind of report (`exception was never retrieved`, `exception in shielded
  future`, …) and the exception in the fixed vocabulary STM errors use
  elsewhere, at ERROR on `memtomem_stm.utils.loop_exceptions`.
  **Behavior change**: these reports move from the `asyncio` logger to
  `memtomem_stm.utils.loop_exceptions` and no longer carry the task, future or
  callback `repr()`, the traceback, or the exception's message; what remains
  is the summary other STM errors show (type name, status or error code,
  pydantic validation error types, and the text of an STM-written
  response-shape error). A host that mounts STM's lifespan on its own event
  loop keeps its own handler. Not covered: in asyncio's debug mode
  (`PYTHONASYNCIODEBUG=1`), the slow-callback warning, which asyncio logs
  directly with the slow task's repr (for a finished task, its exception
  included).
- With a `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<NAME>__*` variable set, a FIFO
  with no writer at the proxy config path no longer blocks startup. The settings
  parse reads the file once more on its own to complete that server, and 0.8.0
  left that read as it was (#1683, issue #1651).
  **Behavior change**: that read now refuses a FIFO or device already at the
  path before opening it, and such a path contributes nothing to the override.
  Unless another settings source supplies them, fields the environment omits
  take their defaults, and an override without the required `prefix` fails
  validation. A FIFO whose writer sent a config with a matching entry used to
  supply the omitted fields, when the combined entry validated, and is now
  refused: with no other source, a `COMMAND`-only override fails validation,
  and one that sets `PREFIX` gets defaults instead of the FIFO's values.
- A `claude` or `codex` CLI call that `mms` makes (`claude mcp get`, `add`,
  `add-json` and `remove`, `claude plugin list --json`, and `codex mcp get`,
  `add`, `remove` and `list --json`) and that times out or is interrupted now
  also kills the CLI's process group on POSIX where that is safe, so a
  launcher's worker no longer stays running (#1710, issue #1704). The 5s timeout killed only the process
  `mms` started; the `claude` that Volta installs is a launcher, and the
  process doing the work stayed alive with PPID 1, still blocked on what
  stopped it (a FIFO `~/.claude.json` in the report). On POSIX, with
  `SIGCHLD` at its default disposition, the CLI now leads its own session and
  a timeout or an interrupt sends `SIGKILL` to that process group while the
  started process is still unreaped (so its pid cannot have been reused); if
  the group cannot be signalled, only the started process is killed. A
  descendant that left the group is not reached. With `SIGCHLD` ignored or
  handled, and on Windows, only the started process is killed, as before.
  **Behavior change**: on POSIX with `SIGCHLD` at its default, such a timeout
  or interrupt also kills the processes in the CLI's group, as long as the
  started process has not been reaped yet.
- The documentation no longer claims more than the code does (Documentation
  only):
  - The README's opening states what the proxy combines and where its reach
    ends: only servers registered with STM, one stdio process per client, and
    a host's built-in tools bypass it. It no longer promises outcomes nothing
    measures or a "substantial" reduction with no workload-wide estimate
    behind it. The README is also the PyPI description (#1765).
  - The configuration and environment-variable docs state when an env
    override of one field of a file-declared upstream is completed from the
    file, with two measured cases where it is not (#1726, issue #1603).
  - The `--json` contract no longer says a `mms tune --json` preview can meet
    a config lock failure; only the rejected `tune --json --apply` can, as a
    plain `Error:` line with exit 1 (#1730, issue #1605).
  - `docs/reference/cli-gateway.md` says that naming the publish target adds
    no probe of its own, instead of saying that the bundle path is never
    checked outside `strict`: Click checks an explicit `--bundle` while it
    parses the command line (#1731, issue #1623).
- The Toolgraph policy gateway guide's walkthrough follows the layout Toolgraph's
  quickstart creates: it registers the quickstart's own fixture and compiles with
  the installed `toolgraph` from `toolgraph-quickstart`, instead of assuming a
  Toolgraph source checkout. Documentation only. (#1685, issue #1585)
- Closing an upstream connection, and the setup path whose transport cancels
  the connection's owner, now tell the caller's own cancellation from the
  owner's or unwind's by where it arrives, not by the caller's `cancelling()`
  count (#1737, issue #1570). The wait no longer uses `asyncio.shield()`, whose
  `CancelledError` is the same in both cases. A count says how many
  cancellation requests are outstanding, and it misread two callers.
  **Behavior change**: a caller whose count is still set from a cancellation it
  caught earlier without `uncancel()` now gets the outcome of an owner or
  unwind that itself ended cancelled: for an owner, a clean close when its
  unwind recorded no failure (and that failure's report when it did); for a
  stack unwind, a failed close (`ConnectionError`); in setup, the setup
  failure. Before, it got `CancelledError`, as the 0.8.0 entry for #1646 says.
  A caller whose cancellation reaches it while its wait is still pending gets
  its `CancelledError`, even when it is `uncancel()`ed before it resumes;
  before, closing an owner returned while the owner was still unwinding. An
  unwind failure that no caller is left to read is no longer reported to
  asyncio's exception handler as never retrieved (or, as Python 3.14.7 did for
  the `shield()` wait, as a shielded future's exception), as long as the loop
  runs the unwind's completion callback. Still reported: an unwind that
  `asyncio.run()` cancels at shutdown and that then fails, and one that fails as
  a manually run loop stops, when the loop is closed before it runs that
  callback.

## [0.8.0] — 2026-12-01

### Upgrade notes

- **Some configurations that 0.7.11 accepted now fail validation.**
  `surfacing.timeout_seconds` and the proxy's deadline fields must be finite:
  `inf`, `infinity` and spellings that read back as infinity are refused
  (#1564, #1601). A settings value decoded from JSON that nests more than 100
  levels is refused, even under a key inside it that the config ignores
  (#1598). The timeout check applies to the value in effect after the flags
  a hook command or an MCP registration pins: with
  `MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS=inf` and no pinned finite value,
  the MCP server and `mms daemon run` exit 1 and the hook passes the tool
  output through. A new `mms register` / `mms init` registration carries
  `MEMTOMEM_STM_SERVER_FLAGS`, which outranks the plain variables beside it,
  and a malformed one stops the server (#1545); an existing registration keeps
  only the plain variables until it is rewritten, for example with
  `mms register --replace-registration`.
- **Several commands now refuse where 0.7.11 wrote.** Commands that write
  `stm_proxy.json` exit 1 with `config_env_rejected` while the bare
  `MEMTOMEM_STM_PROXY` variable is rejected (#1635). `mms init` writes nothing
  when an invalid `MEMTOMEM_STM_*` value blocks its registration (#1628).
  `.mcp.json` registration by `init` / `register`, `eject` to any target, and
  `prune` from Claude Desktop refuse a destination that is, or may be, the
  proxy config (#1645); registration through the Claude or Codex CLI is not
  checked. `mms hook install` refuses a deadline the hook command cannot carry
  (exit 2 for the flag, exit 1 for a resolved value; #1521) and exits non-zero
  when two owned handlers differ in a setting it would carry over (#1516); it
  no longer refreshes or removes a Claude Code handler with a non-Bash
  `shell` (#1532). `mms add --from-clients` without `--all` or `--select` now
  asks before saving when one server is picked and stdin is a terminal
  (#1619).
- **Non-regular files are refused instead of blocking or reading as empty.**
  A FIFO, device or directory at the Toolgraph bundle path (#1633), the
  selection dataset or log (#1659), the selection telemetry path (#1671), or
  `registry.toml` / `import_state.toml` (#1672) is refused; a proxy config path
  the OS cannot examine loads as unreadable (#1647). An empty
  `MEMTOMEM_STM_PROXY__CONFIG_PATH` now means the default file in the server
  too (#1634).
- **This version changes each store the first time it opens it.** The
  response cache is emptied on its first successful open (cache key schema
  v9); stop every proxy of the previous release before starting this one
  (#1580). The surfacing feedback store adds `surfacing_rollup` with three
  triggers (#1660); with progressive-read collection enabled, the MCP server
  adds `progressive_reads_rollup` with its trigger (#1526) and
  `selective_reads_daily` (#1619) to its progressive-reads database
  (`stm_feedback.db` by default); `proxy_metrics` gains
  `context_query_source` when this version first opens it to write, `mms tune`
  included (#1542). Reverting does not remove them.
- **`mms stats` output changes.** `--all-time` covers surfacing and
  progressive delivery, or says they are unavailable (#1660, #1526); a coverage
  line can appear under a filter, and drifted hook status counts are labelled
  retained (#1546, #1549). The compression block adds a `_context_query` line
  when retained MCP rows record whether a query was supplied (#1542), the `Window:` text changed
  (#1658), and the summary and `--all-time` JSON gain scope fields.
  `mms stats` and `mms tune` report a configuration error where a very long
  variable name used to end in a traceback (#1611).
- **The hook's runtime flags win over the environment.** A flag of the
  `mms hook` command is no longer outranked by another letter-case spelling
  of its variable, a case-variant JSON key or a `null` block, in the hook, its
  daemon and doctor (#1534, #1543). The outer backstop follows the built
  surfacing timeout (#1588), and the daemon deadline keeps its one-second
  grace except beside the largest word that reads back finite, which can
  change the daemon word install writes in its last digit (#1600).
- **Toolgraph policy checks follow live edits and the environment.** A
  running STM re-checks an unchanged bundle when `agent_id`, the profiles or
  the bundle path change; under `strict` a bundle that no longer matches
  denies proxied calls without a restart (#1609). An `eligible_tools` reply
  nested too deeply is a protocol error (#1559). `mms gateway status` and
  `explain` describe the config with the environment applied; a runtime
  configuration the server cannot start from, a too-deep `MEMTOMEM_STM_PROXY`
  value included, is now `config_invalid`, and a file that becomes unreadable
  between their reads `config_unreadable`, in `--json` too (#1587, #1598); and
  `gateway mode` warns about environment overrides, profile mismatches and a
  directory at the bundle path (#1599, #1620, #1632).
- **Some delivered responses change.** When the upstream text block carries
  metadata and the response is delivered as plain text, surfaced memories and
  the auto-index notice arrive as separate text blocks without it (#1667).
  `read_more` / `select_chunks` continuations carry the block's annotations
  and `_meta` where they fit, so a structured continuation can hold less
  content and a selection that fit before can return `budget_exceeded`; with
  a SQLite pending store, a credential in that metadata refuses the
  persistent write, so progressive delivery falls back to passthrough (or a
  fitted truncation) and selective and hybrid to truncation (#1539). Cleaning no longer pairs markup across blocks (#1538). A reply that
  exactly fills `max_upstream_chars` no longer gets the truncation notice
  (#1536) and keeps a following empty block's separator (#1630). A reply the
  SDK rejects is recorded as a `protocol` error and counts in tool health
  (#1525).
- **Shutdown and close report failures instead of escaping.** Under anyio
  4.16 (locked by this release), an upstream owner's cancelled or mixed
  cleanup failure no longer cuts a signalled shutdown short with exit 1
  (#1569, #1608). Closing an injected upstream connection raises
  `ConnectionError` for an unwind that is cancelled or fails with a
  non-`Exception` group; an `Exception` keeps its type, and a
  `KeyboardInterrupt` or `SystemExit`, bare or in a group, propagates (#1646);
  a `KeyboardInterrupt` or `SystemExit` raised while a cancelled setup unwinds
  now propagates (#1643). An
  idle LTM owner closes its own MCP client on shutdown (#1610), and a failed
  background task logs without a traceback (#1655).
- **`mms doctor` and `mms health` advice changes.** Doctor builds the hook's
  configuration from the registered command's words (#1512), names that
  command's options and `mms daemon … --hook-command claude` where they
  decide the outcome (#1513, #1517, #1518, #1535), names every variable that
  sets `use_daemon` (#1625, #1642), stops advising `mms daemon start` with an unusable
  discovery key (#1520), and with `--config` puts the file in the daemon
  commands, through `env` on POSIX (#1558, #1579). The deadline in the
  detail and the `export` advice is printed exactly, and flag advice is
  rounded up to a value the hook keeps (#1593); an extreme deadline no longer
  aborts the report (#1575).
- **Metrics trimming nests across writers.** When every writer runs this
  release, a metrics source written at different `max_history` caps and
  starting at or below the highest one stays within that cap plus 63 rows; a
  source already above it falls to the cap within one largest interval of
  writes. A single writer at some caps trims a little more often (#1674).
- **CLI text only.** `mms init --help`, `mms register --help`,
  `mms prune --help` and `mms gateway status --help` changed (#1578, #1552,
  #1641); `mms host scan --from`, `mms project show` and its unknown-name
  error print one more line (#1581, #1551, #1556).

### Added

- `tool_relevance.ranker` (default `bm25`, the only implementation so far)
  selects the tool-relevance ranking implementation from a registry. The proxy
  constructs its ranker through that registry by the configured name;
  `mms selection replay` goes through the same registry but always asks for
  `bm25`. Each implementation stamps its own `ranker_version` values. With the
  default, every selection record and stamp is unchanged. This is the seam a
  learned ranker would plug into, so that going back to BM25 is a config edit,
  unless the environment sets `ranker` (`MEMTOMEM_STM_PROXY__TOOL_RELEVANCE__RANKER`,
  or the JSON block variables), which overrides the file (#1656, part of #469).
- `mms try` runs a local issue thread through direct MCP and through STM, verifies
  its decision and evidence, and reports text sizes including follow-ups (#1619).
- A single-server guided import previews the destination and prefix, asks for
  confirmation in a terminal, then prints
  client-specific registration, a first lookup, verification and rollback (#1619).
  **Behavior change**: `mms add --from-clients` (`--import`) without `--all`
  or `--select`, when one server is picked and stdin is a terminal, now asks
  "Save this upstream to STM?" before saving (answering no saves nothing).
  Any import that saves exactly one server, `--all` and `--select` included,
  then prints the registration, lookup, verification and rollback lines
  (not with `--json`). When it finds no server it adds a line pointing a
  Codex-only definition to `mms import --from codex`.
- `mms stats --all-time` now covers the **Surfacing** counts too: surfaced and
  withheld events, distinct tools, opportunities and feedback ratings include
  the rows that `surfacing.stats_retention_days` purged, through a
  never-pruned `surfacing_rollup` table fed by database triggers on
  `surfacing_events`, `surfacing_opportunities` and `surfacing_feedback`. Fault
  and diagnostic lines keep their 7-day window. Rows purged before the rollup
  was installed cannot be counted; on a feedback DB surfacing had already
  written to, a **Possibly incomplete before** line gives the installation
  time. (#1660, issue #1650)
  **Behavior change**: the first time this version's surfacing feedback store
  opens `stm_feedback.db` (MCP server or daemon, when they persist surfacing
  data) it adds `surfacing_rollup`, `surfacing_rollup_meta` and three
  triggers; reverting does not remove them, and older versions keep feeding
  the rollup through the triggers. To reset the history, delete from the
  three tables before `surfacing_rollup` in one transaction (recipe in
  `docs/cli.md`); never drop `surfacing_rollup` while the triggers exist.
  `--json` gains `surfacing_scope` and `surfacing.scope`. A stored rating or
  gate decision that is not valid UTF-8 now counts under `other` instead of
  making the surfacing summary unreadable.
- `mms stats --week` shows per-tool activity for the last seven UTC dates and
  native hook observations. With read telemetry enabled, successful selective
  follow-ups now increment a local daily per-tool count (#1619).
  **Behavior change**: with progressive-read collection enabled, the MCP
  server adds a `selective_reads_daily` table to its progressive-reads
  database (`proxy.progressive_reads.db_path`, `stm_feedback.db` by default)
  and counts there, by date, server and tool (no keys or content), each
  successful `stm_proxy_select_chunks` call on a response this version
  delivered with collection enabled; purged with `retention_days`.
- `mms init --help` and `mms register --help` now describe where `init` looks
  for servers and mark `--mcp` as the older flag; `docs/cli.md` matches, and
  its scripting examples use `--client`. (#1578, issue #1554)
  **Behavior change**: the `--help` text changed; the command options,
  defaults and behavior did not.
- The Toolgraph policy gateway guide adds a section on giving each agent role
  its own tool set: one bundle, config file and STM registration per role. It
  says that the registration, not the caller, carries the role, and which STM
  stores the roles still share. `docs/use-cases.md` links it (#1584).
- `MEMTOMEM_STM_ALWAYS_LOAD_FEEDBACK_TOOL=true` adds
  `_meta: {"anthropic/alwaysLoad": true}` to `stm_surfacing_feedback` only.
  Claude Code reads the key as "load this tool upfront" instead of deferring it
  behind tool search; with tool search active, a server entry with
  `"alwaysLoad": false` still defers it. Off by default; read once when the
  server starts. In the owner's #1033 pilot of the same metadata, the initial
  request's input total (cached input and host overhead included) was 657
  tokens higher in every pair. Whether it raises rating uptake in practice is
  not measured (#1589, issue #1033).
- `mms host scan --from <host>` suggests scanning every host when the
  single-host scan returns no entries from that host's configs (#1581).
  **Behavior change**: in that case the text output has one more line under
  `No MCP entries discovered in <host>.`:
  ``Run `mms host scan` without --from to check every host.`` A scan of all
  hosts, a scan that returns entries and `--json` output are unchanged.
- `docs/use-cases.md` adds a scenario for reading how much text native tools
  return, per host and tool, with `mms stats --source hook`. It says what a
  row holds and why the totals are an inventory rather than a savings figure
  or a comparison between hosts, and links the references for the rest. The
  page's opening and its evidence rules now cover a hook-observed scenario
  (#1576).
- `mms prune --help` shows preview and prune examples, and says that the
  upstream stays in STM's config. The sentence "STM's own config is not
  touched." is gone: a prune may update the upstream's recorded origin.
  (#1552, issue #1397)
  **Behavior change**: `mms prune --help` output is longer and one sentence in
  it is corrected; the command's options and behavior are unchanged.
- `mms stats` reports how many proxied responses carried `_context_query`
  (#1542).
  Query-aware compression needs the agent to supply that argument, and
  `proxy_metrics` did not record whether it did. A proxied call that
  the proxy records as successful, and whose upstream result has a text block, now stores `agent` or `none` in a new
  `context_query_source` column of `proxy_metrics`; the row does not store
  the query's text. The compression block prints `Context query supplied on N of M
  observed live MCP responses` under the MCP figures, and `--json` carries
  the two counts as `context_query` inside `compression` and inside the
  `mcp` entry of `compression_by_source` (`null` in the `hook` entry). Failed calls, upstream results with no text
  block, cache hits, `mms hook` rows and rows written before this version
  are not counted, and the figure covers the retained rows only, so it is
  absent under `--all-time`. See
  [Measuring whether queries arrive](docs/compression.md#measuring-whether-queries-arrive).
  **Behavior change**: the first time this version opens `proxy_metrics` to
  write (the MCP server with metrics enabled, or a `mms tune` preview of an
  existing file) it adds the `context_query_source` column; `mms stats`
  prints one more line in the compression block when retained MCP rows
  record whether a query was supplied, and `--json` gains `context_query`.
- `mms stats --all-time` now covers the **Progressive delivery** block too
  (#1526, issue #1328, part B of #1316). Reads removed by the
  `proxy.progressive_reads.retention_days` purge at server start were lost,
  so its produced and delivered chars covered only that window (90 days by
  default). A database trigger now folds every deleted `progressive_reads`
  row into a never-pruned `progressive_reads_rollup` table in the
  progressive-reads database (`stm_feedback.db` by default), one row per
  response and tool, so a response purged in
  part is still counted once. It is installed when the MCP server of this
  version starts with progressive-read collection enabled, before that
  start's purge; reads purged earlier are counted as lost, not recovered.
  Until then `--all-time` reports the progressive totals as unavailable.
  `--json` adds `progressive_scope`, and a `rollup` coverage object under
  `progressive` in all-time mode. Without `--all-time` the text output is
  unchanged; the JSON gains `progressive_scope: "retained"` and a `scope` key
  in `progressive`. To reset the history, delete from `progressive_reads` and
  then from `progressive_reads_rollup` in one transaction; never `DROP` the
  rollup table while its trigger exists.
  **Behavior change**: the first start of this version's MCP server with
  progressive-read collection enabled adds `progressive_reads_rollup` and its
  trigger to its progressive-reads database (`stm_feedback.db` by default); `mms stats --all-time`'s Progressive delivery
  totals include purged reads, or read as unavailable until the rollup is
  installed, and the summary and `--all-time` `--json` gain the fields
  above (`--week` has its own schema).
- `memtomem_stm.proxy.exploration_pool` ships the risk-confined
  exploration-pool predicate for a future tool-selection bandit (#1662, part
  of #470): given ranked rows, it returns which candidates an exploration step
  could draw from and why each other one is excluded. Nothing in the proxy
  calls it yet, so tool selection and every output are unchanged.

### Changed

- `surfacing.timeout_seconds` must be finite, as `hook.daemon_timeout_seconds`
  already is (#1564, issue #1522). `inf` was accepted but was not "no
  deadline": on the shared-daemon route, the LTM operations that use the
  full surfacing timeout turned it into a request deadline the daemon wire
  cannot carry, so the daemon client sent nothing; and a hook command drops
  it when reading its flags. `mms register` and `mms init` now write the
  largest finite values (such as `1.7976931348623157e308`) into a
  registration with a spelling that reads back finite; they used to write
  `1.79769313486232e+308`, which reads back as infinity.
  **Behavior change**: when the surfacing timeout in effect — after the
  flags a hook command or an MCP registration pins — is `inf`, `infinity`
  or a spelling that reads back as infinity, `STMConfig` construction now
  fails, and the command handles it as it handles any other invalid
  `MEMTOMEM_STM_*` value. Measured with
  `MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS=inf`: `mms hook --host claude`
  passes the tool output through (`{}`, exit 0) and logs the variable's
  name; `mms daemon run` and the MCP server log it and exit 1 (all three
  started with this value before). `mms hook install` exits 1 with
  "invalid MEMTOMEM_STM_* configuration prevented resolving the hook
  runtime policy", also with `--surfacing-timeout`; with
  `--inherit-runtime-env` it still installs, and the installed hook fails
  its build when it runs only if the value is still in the environment the
  hook runs in. A hook command that pins a `--surfacing-timeout-seconds`
  such as `3` builds over an ambient `inf`. Other commands that build
  `STMConfig` from the environment
  (`mms daemon start`/`status`/`restart`/`stop`, `mms init`/`register`,
  `mms doctor`, `mms status`/`list`/`health`, `mms stats`) keep their
  existing handling of an invalid value; that was not re-measured here.
- The proxy's deadline fields must be finite, as `surfacing.timeout_seconds`
  now is (#1601, issue #1560): per upstream `connect_timeout_seconds`,
  `call_timeout_seconds` and `overall_deadline_seconds`, and
  `lock_timeout_seconds`, `llm_timeout_seconds`, `toolgraph.timeout_seconds`
  and `relevance_scorer.embedding_timeout`.
  **Behavior change**: `inf` (in `stm_proxy.json`, `Infinity`) is now
  refused for each of them; it was accepted before (for `call_timeout_seconds`
  only when `overall_deadline_seconds` was `inf` too). `nan` and `-inf` were
  already refused and now report `finite_number`. Measured with
  `MEMTOMEM_STM_PROXY__LOCK_TIMEOUT_SECONDS=inf`, the MCP server exits 1
  (it started before); with `"lock_timeout_seconds": Infinity` in the file,
  `mms config validate` and `mms tune` exit 1 (exit 0 before). An invalid
  value is handled as any other invalid proxy config is.
- `mms project show NAME` now points to `mms project list` when `NAME` is
  unknown (#1556, issue #1553).
  **Behavior change**: the unknown-name error on stderr gains
  ``Run `mms project list` to see known projects.``, with or without `--json`.
- `mms project show` now says how to enable an MCP when the project has none
  enabled (#1551, issue #1395).
  **Behavior change**: in text mode one more line follows
  `Enabled MCPs: (none)`, naming `mms project enable <mcp>`; `--json` output
  is unchanged.
- `mms stats`'s `Window:` line and `mms stats --help` now say that rows are
  trimmed at the `max_history` of the process doing the trimming, which can
  differ from the value this config resolves, and that `mms hook` takes its
  value from its environment, not from the proxy JSON (#1658, issue #1631).
  The line used to say this config caps each source.
  **Behavior change**: the `Window:` text and the help text changed; this
  entry changes nothing that is counted or trimmed (trimming changes in the
  #1674 entry).
- `mms gateway status --help` now says the bundle is checked only when
  `toolgraph.enabled` is true and `toolgraph.source` is `bundle` (#1641, issue
  #1639); `docs/reference/cli-gateway.md` says when `status --json` validates
  and identifies the bundle.
  **Behavior change**: the `--help` text changed; the command did not.

### Fixed

- `mms hook install` no longer writes a deadline the installed hook command
  would drop when it reads its flags (#1521, issue #1492).
  **Behavior change**: `--surfacing-timeout` with `inf`, `infinity`, `nan`,
  `1e400` or a finite value whose hook spelling reads back as infinity (such
  as `1.7976931348623157e308`) is now a usage error (exit 2); 0.7.11 installed
  it (exit 0). A surfacing or daemon deadline resolved from the environment or
  config whose hook spelling overflows (such as
  `MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS=1.7976931348623157e308`) now
  stops install with exit 1 and an error naming the field and its variable. An
  ambient surfacing `inf` fails configuration first (see the #1564 entry).
  `1e308` still installs.
- `mms init` now resolves the MCP registration's runtime policy before it
  writes `stm_proxy.json` (#1628, issue #1604). With an invalid
  `MEMTOMEM_STM_*` value it used to write the proxy config, fail the
  registration with exit 1, and then refuse a rerun with "config already
  exists".
  **Behavior change**: `init` (and `init --resume` when the config does not
  exist yet) now exits 1 with "the proxy config was not saved; correct the
  variable and rerun the same command" and writes neither file. `register` and
  `init --resume` on an existing config are unchanged.
- A host write whose destination is the proxy config itself is now refused
  (#1645, issue #1636). `mms eject <server> --keep --config C --to
  mcp-json:C` used to exit 0 and merge an `mcpServers` block into `C`, and an
  entry already in `C` took eject's skip-write path, was "verified" against
  that same file, and the upstream was removed.
  **Behavior change**: `init`/`register` JSON registration, `eject` to any
  target, and `prune` (also `add --from-clients --prune` and
  `init --prune-originals`) from Claude Desktop now refuse a destination that
  is the proxy config, or that cannot be shown not to be (a permission error,
  a symlink loop, an unexpandable `~user`), naming both paths; the refused row
  gets its own manual step. Other destinations behave as before.
- Two processes that write the same metrics source with different
  `metrics.max_history` values no longer leave it untrimmed for thousands of
  rows (#1674, issue #1664). Examples are two hook hosts with different
  `MEMTOMEM_STM_PROXY__METRICS__MAX_HISTORY`, or two servers on different
  configs sharing one file. Each writer trimmed on its own interval of
  `max_history // 100` rows, clamped to between 1 and 64. Two intervals such
  as 64 and 63 shared a boundary only every 4,032 rows, and a crafted order of
  writes held the source 3,931 rows above the higher cap. That clamped interval
  is now rounded down to a power of two, so the boundaries nest. A source
  shared by such writers, starting at or below the highest cap, stays within
  that cap plus the largest interval minus one, as long as every writer runs
  this release. A source already above it falls to at most that cap within one
  largest interval of writes to it. The lower caps are still not enforced on a
  shared source. Where the clamped interval is not already a power of two it
  gets shorter, so the longest stretch of writes between trims shrinks: 8
  instead of 10 at a cap of 1,000, and 32 instead of 63 at caps from 6,300 to
  6,399. Caps below 200 and the default cap of 10,000 keep their intervals.
  **Behavior change**: a shared source written at different caps, starting at
  or below the highest one, now holds at most 63 rows above that cap, where it
  could hold thousands more. At an affected cap, a single writer's source can
  sit fewer rows above the cap before a trim (at most 7 instead of 9 at a cap
  of 1,000).
- A FIFO or device found at `selection_telemetry.path` no longer blocks the
  selection-telemetry writer or `stm_selection_stats` (#1671, issue #1661; the swaps
  listed under "Not covered" below are the exception). With a FIFO
  that had no reader, the writer's open at server startup did not return, so
  the server did not start, and an append on a proxied call would have blocked
  the event loop; the stats read blocked on a FIFO with no writer, on the event
  loop when the rotation lock was not taken.
  **Behavior change**: a FIFO or device found at the path is now refused. At
  startup selection telemetry is disabled with the existing
  `Selection telemetry init failed` warning, and `stm_selection_stats` then
  says selection telemetry is disabled. One that replaces the log while
  telemetry is running is counted as a write error on the next append (the
  selection is not paired), and `stm_selection_stats` reads no persisted records
  from it, as for an unreadable file: it says none are recorded yet, or shows
  only this process's live counters. A device such as `/dev/null` used to
  accept and drop every record; it now disables telemetry at startup. Not
  covered: a FIFO swapped in for the active log while a rotation renames it
  (issue #1673), and a device swapped in between the type check and the open.
- The Toolgraph policy gateway guide's walkthrough now sets `toolgraph.agent_id`
  to the bundle's agent before applying the review bundle (it defaults to
  `stm-proxy`, so the bundle was reported invalid), and compiles the strict
  bundle to its own path and switches to it with `mms gateway mode strict
  --bundle … --apply`, instead of overwriting the active review bundle first.
  `docs/use-cases.md`'s shared-daemon scenario now says which proxy state is
  kept in memory and which is shared on disk. Documentation only. (#1670, issue
  #1582)
- A FIFO with no writer at a path a few config readers open no longer blocks
  the command forever (#1672, part of issue #1349). `mms hook install` and
  `mms hook uninstall` now refuse a host hook config that is not a regular file
  (`cannot read …`, or `cannot re-read …` when it became one after the plan);
  the host config is left untouched and no backup is made. A project
  `.mcp.json` that is not a regular file is reported as not inspected
  (`mcp_json_unreadable`), as an unreadable one already was. These reads keep
  `read_text`'s newline translation, so a CRLF config reads as before. Still
  unchanged, and still blocked by a FIFO: the MCP server discovery readers for
  Cursor, Codex and Claude Desktop, and the `~/.claude.json` reader.
  **Behavior change**: a directory, FIFO or other non-regular file at
  `registry.toml` or `import_state.toml` now fails an `mms` command with the
  usual state-error report (`expected a regular file; repair this path`). It
  used to read as an empty registry or sidecar. A missing file is still empty.
- Closing an upstream connection that has a `stack` and no owner (one handed to
  the proxy manager by a library caller or a test; the connections STM opens
  itself are owner-managed and were already covered by #1568 and #1572) now
  reads its unwind's failure by the owner's rule (#1646, issue #1618). An
  unwind that ended cancelled, or that failed with a group mixing cancellation
  with a real error, is reported as a failed close (`ConnectionError`); an
  ordinary exception, and a `KeyboardInterrupt` or `SystemExit` alone or in a
  group, are still raised as is. A caller that is itself being cancelled or
  closed still gets its own `CancelledError` or `GeneratorExit`, the
  cancellation judged by its `cancelling()` count exactly as for an owner. An
  unwind that raises a bare `GeneratorExit` still passes it through as before,
  since it cannot be told apart from one thrown into the caller. Before, the
  unwind's failure was re-raised as is, which passed the `except Exception`
  guards in `stop()`, the double-start guard, reconnect and retirement and cut
  them short.
  **Behavior change**: a library caller closing such a connection now receives
  `ConnectionError` for those unwind failures instead of the `CancelledError`
  or `BaseExceptionGroup` that used to escape its `except Exception` handlers.
  As on the owner path, a caller whose
  `cancelling()` count is still set from an earlier cancellation it caught
  without `uncancel()` gets an unwind's own cancellation as `CancelledError`.
- A background task that fails now logs its failure without a traceback
  (#1655, issue #1644). The `Background <stage> task failed for <server>/<tool>`
  warning used to attach one, and a traceback can include the messages of an
  exception and of an exception group's members; a transport error's message
  can quote a credentialed upstream URL. A background reconnect that ends in a
  group holding a `KeyboardInterrupt` or `SystemExit` beside such an error is no
  longer also raised from its done-callback into asyncio's exception handler,
  which logged the group with its traceback. Nor is it handed to that handler
  when a tool call stops waiting for that reconnect at its deadline (or reaches
  the wait with its deadline already spent): the call used to wait through
  `asyncio.shield`, which could hand the reconnect's later failure to that
  handler, and the handler could log the transport error's text.
  **Behavior change**: that warning no longer carries a traceback (#498 added
  one), and its message now shows the failure as the awaited paths' messages
  do: the text of an error STM wrote itself (a policy denial, a lock timeout)
  when there is one, otherwise the same fixed summary as before (the type,
  and an HTTP status where there is one), capped at 500 characters.
- In a response delivered as plain text, surfaced memories and the auto-index
  notice no longer carry the upstream text block's `annotations` or block
  `_meta` (#1667, issue #1666). They were written into the same block as the upstream
  text, so a block marked `audience: ["user"]` delivered the memories under that
  audience, cold and on cache hits.
  **Behavior change**: when the upstream text block carries metadata and the
  response comes out as plain text (legacy delivery, or a structured-delivery
  tool whose response is plain text), the notice and the memories arrive as
  separate text blocks without metadata: `[notice, upstream text, memories]`
  for `append`/`section`, and `[notice and memories, upstream text]` for
  `prepend`. A progressive first chunk and its `stm_proxy_read_more` footer stay
  in the upstream block. Surfaced text that does not keep the response text
  unchanged at the end its `injection_mode` names stays in the upstream block,
  as before; the notice is still split off. Responses whose text block has no
  metadata are unchanged. A structured JSON envelope is unchanged: there the
  memories and the notice are `stm.supplements` fields of the one block, which
  keeps the upstream block's metadata.
- `mms selection replay` no longer blocks when `--dataset` or the telemetry log
  (`--log`, or `selection_telemetry.path`) names a FIFO or a device (#1659, issue
  #1649). With a FIFO that had no writer, replay did not return;
  `mms selection feedback` reads the log through the same reader.
  **Behavior change**: such a path is now refused when the dataset or log
  reader reaches it. Replay exits 1 with
  `cannot read dataset: <name>: [Errno 22] not a regular file` or
  `cannot read telemetry: <name>: [Errno 22] not a regular file`, and feedback
  reports `log_unreadable`. A device used to be read; it is now refused without
  being opened. A directory given as `--dataset` or `--log` is unchanged: Click
  rejects it with exit 2 before either reader runs. These two readers now use
  the same regular-file read as the Toolgraph bundle loader (#1622) and the
  proxy config loader (#1638).
- A proxy config path that the OS cannot examine now loads as unreadable
  instead of stopping the server (#1647, issue #1638). A symlink loop in the path
  (`RuntimeError`, Python 3.12) or a directory without search permission
  (`PermissionError`, Python 3.12 and 3.13) escaped the loader, so the server
  did not start. The failure is now reported like a file that cannot be read:
  the server starts on env/default config and `stm_proxy_health` names the
  exception class. The loader now asks the OS about the path as written and
  resolves it only to name it in log lines, and reads only a regular file: a
  FIFO or device at the config path is refused as unreadable instead of
  blocking that read, as the policy bundle already was (#1622).
  `mms config validate` reads the path the same way, so it no longer passes a
  spelling the server treats as missing or unreadable.
  **Behavior change**: where these layouts did not escape — the loop on Python
  3.13, both on 3.14 — they used to read as a missing file, and now read as
  unreadable, so commands that use the shared loader report a config error
  instead of using defaults. A path like `loop/../proxy.json`,
  `file/../proxy.json` or `missing/../proxy.json` used to load the `proxy.json`
  next to it, and now reads as unreadable or missing, which is what the OS
  reports for it; `mms config validate` now reports such a path as `missing` or
  `invalid` (exit 1) instead of validating the sibling. A config path naming a
  FIFO used to block the config load at startup and on reload, and
  `mms config validate`; those now read it as unreadable, and a running server
  keeps its last good config. A running server's config reload now follows the
  configured path, so a symlink retargeted after startup is reloaded, where it
  used to keep reading the file it resolved to at startup. The
  `stm_proxy_health` warning now reads `proxy config file could not be loaded`.
  Not changed: when a `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<NAME>__*`
  variable is set, the settings parse reads the file once more on its own, and a
  FIFO there still blocks startup; and the checks `mms` commands make on the
  path themselves (before the shared loader runs), so a looped path can still
  stop such a command on Python 3.12.
- Upstream connection setup no longer turns a `KeyboardInterrupt` or
  `SystemExit` raised while a cancelled setup is unwound into a connection
  error; it propagates, as it already does when a connection is closed
  (#1643, issue #1617).
  **Behavior change**: when an upstream's transport cancels the connection
  setup before it completes and unwinding it raises a `KeyboardInterrupt` or
  `SystemExit` (bare or inside an exception group), that error now propagates
  out of `start()` or the reconnect instead of being handled as that server's
  connection failure (recorded as a failed server by `start()`, a failed
  reconnect otherwise). A setup that fails with its own error still raises
  that error.
- A Toolgraph policy bundle path that names a FIFO, a device or another
  non-regular file is now refused instead of read (#1633, issue #1622). With a FIFO
  that had no writer, strict startup, `mms gateway status` and
  `mms gateway explain` blocked and did not return, while `gateway mode strict`
  warned that strict mode would refuse to start.
  **Behavior change**: such a path is now rejected like an unreadable bundle.
  Strict refuses to start (and withholds every tool on a live reload), review
  degrades, `gateway status` reports it invalid, and `gateway explain` fails
  with `bundle_unreadable`. The message reads
  `cannot read policy bundle <path>: [Errno 22] not a regular file`. A device
  such as `/dev/null` used to be read and then rejected as malformed JSON; it is
  now refused without being opened.
- An empty `MEMTOMEM_STM_PROXY__CONFIG_PATH` now reads as unset in the server
  too, as it already did in `mms` (#1634, issue #1624). Settings used to turn it into
  the working directory, so the server never loaded the file that `mms add`,
  `mms gateway mode --apply` and the other commands write. The same holds for
  `"config_path": ""` in a `MEMTOMEM_STM_PROXY` payload. A `--config ""` flag
  and a `config_path` stored in the config file are unchanged.
  **Behavior change**: a server started with the empty value used to try the
  working directory, log `IsADirectoryError` and start without a config file.
  It now looks for `~/.memtomem/stm_proxy.json` instead. When that file is
  missing or does not load, startup continues as it did before without a file.
  A settings validation failure still stops startup before the main file load
  (upstream-server completion may already have read the file by then).
- Commands that write `stm_proxy.json` no longer write while the bare
  `MEMTOMEM_STM_PROXY` variable is rejected (not valid JSON, a JSON value other
  than an object or `null`, or nested too deeply), and `mms stats` reports
  that state (#1635, issue #1596). A rejected block is dropped whole, with any
  `config_path` it named, so `add` and `remove` wrote the default file and exited 0.
  **Behavior change**: `add`, `init`, `remove`, `surfacing <name> on|off`,
  `prune` and `eject` (except `--dry-run`), `tune` (preview and `--apply`),
  `gateway mode --apply` and `project route --apply` exit 1 with
  `config_env_rejected` (in the `--json` envelope where the command has one),
  with or without `--config`, and write nothing. `init --resume` on an existing
  file and `eject --keep`, which never write `stm_proxy.json`, still run when
  `--config` names the file. `stats` reports `config_status: "env_rejected"`.
- `mms doctor --measure-ltm` now names, when it finds no daemon route, every
  variable in its environment that sets each `use_daemon` setting it offers
  (`hook.use_daemon`, `surfacing.use_daemon`), and a `null` block that hides
  them (#1625, issue #1565).
  Following the old advice could change nothing: a `MEMTOMEM_STM_SURFACING=null`
  hides the flat variable it asked to export, and a flat `false` outranks an
  edited `MEMTOMEM_STM_HOOK` payload.
  **Behavior change**: in the `ltm measurement` row's next action, each
  `use_daemon` alternative reads `set <block>.use_daemon to true in <names>`,
  on every platform. That replaces `export
  MEMTOMEM_STM_SURFACING__USE_DAEMON=true` and `set hook.use_daemon back to
  true (MEMTOMEM_STM_HOOK__USE_DAEMON, or use_daemon in MEMTOMEM_STM_HOOK)`.
  It adds `remove <names> from the environment (its null hides every …__*
  variable; removing it applies them), then` when a `null` block hides them
  (with several case spellings of the block variable: `(together they resolve
  to null, which hides every …__* variable; removing them all applies those
  variables)`, issue #1640), and names the block's payload (`every spelling of
  the use_daemon key in <name>`) only when the spelling of the block variable
  that settings keeps holds the key. That payload clause is the last item of the
  same list as the flat variable names, joined with one final `and` (#1642, issue
  #1640). Without `--config` it ends in
  ``then rerun `mms doctor --measure-ltm` `` instead of `mms daemon start`, and
  `docs/cli.md` says so. When doctor's build of the registered hook command fails,
  the row names that build and the `env_overrides` row instead of offering
  `hook.use_daemon`.
- `mms gateway mode --apply` now says when the environment overrides what it
  wrote (#1599, issue #1592). It reads the configuration the way the server starts,
  with the command's own `MEMTOMEM_STM_*` values, and checks the strict bundle
  there instead of at the path it just wrote.
  **Behavior change**: when one of the written fields is set by the
  environment, a warning names it and the `Applied` line no longer names a
  publish target. The strict warnings depend on the effective profile, not the
  argument; a bundle path that does not lead to a file reads `no usable policy
  bundle file at …; strict mode will refuse to start with this config and
  environment` (0.7.11: `no policy bundle exists at …; strict mode will refuse
  to start until one is published`), a `strict` profile mismatch is now warned
  too (0.7.11 warned about none), and both say so when the proxy is disabled. If the configuration cannot be read as the server reads it,
  `mode` warns that overrides and the bundle were not checked, instead of
  checking the written path. A bundle path with an unknown `~user` no longer
  ends in a traceback after the write.
- The `mms gateway mode` preview (without `--apply`) now says when the
  environment sets a field it shows or writes (#1632, issue #1614): `exposure.profile`,
  `toolgraph.query_profile`, `toolgraph.enabled`, `toolgraph.source`,
  `toolgraph.bundle_path` or `toolgraph.agent_id`.
  Those values take precedence over the file, so the preview could show a
  profile or bundle path the server would not use. The names come from the
  environment alone; the preview still does not read the config back or check
  the bundle.
  **Behavior change**: in that case stderr has one more line,
  `Warning: the environment sets <fields>, which this command shows or writes; …`.
  With `--config`, a `MEMTOMEM_STM_PROXY` payload that is malformed, or decodes
  to a non-object value other than `null`, now also gets the existing
  `Ignoring … MEMTOMEM_STM_PROXY payload` warning, which until now only a
  preview without `--config` printed. Stdout and the exit
  code are unchanged.
- `mms gateway mode --apply` now warns about a `toolgraph.query_profile` /
  `exposure.profile` mismatch under `review` and `explore` too, where
  `gateway status` already reported the bundle invalid (#1620, issue #1613). The
  warning says the bundle is not adopted: a server starting with that
  configuration runs without a Toolgraph bundle policy (once the proxy is
  enabled, when `enabled` is false), and a running one that reloads into the
  same mismatch keeps its previous bundle snapshot only if it has one. Showing
  the publish target no longer adds a `stat()` of the bundle path under the
  config write lock; under `strict` the startup check makes at most one
  (issue #1607).
  **Behavior change**: under `strict`, a directory at the bundle path reads
  `<path> is a directory; toolgraph.bundle_path must name a policy bundle
  file; strict mode will refuse to start …` instead of the missing-file warning
  (0.7.11: `no policy bundle exists at <path>`), and the `Applied` line no
  longer asks to publish there, as 0.7.11's did. A
  bundle path with an unknown `~user` is no longer named as a publish target.
  Where the `Applied` line would otherwise name it, `strict`'s refusal names it
  instead, and under `review` or `explore` a warning says the path cannot be
  resolved and that no publish target is named.
- Three JSON reads no longer let a `RecursionError` escape on input nested too
  deeply to decode (#1559, issue #1349): the `mms hook` payload, the tool-graph
  `eligible_tools` reply, and a tool-graph consult-cache row. Python's decoder
  raises `RecursionError` there, which is not a `ValueError`, so the `except`
  clauses meant for malformed JSON let it through. Separately,
  `surfacing.grams.unsanitize` raised `ValueError` from `chr()` on a
  `\UXXXXXXXX` escape past U+10FFFF.
  **Behavior change**: such an `eligible_tools` reply is a protocol error and
  follows `on_protocol_error`: `open` keeps STM's own rules, `closed` withholds
  every proxied upstream tool, and `fail_start` still refuses startup, now with
  `ToolgraphStartupError` instead of an uncaught `RecursionError`. Such a
  consult-cache row reads as a miss, and the cache tries to delete it.
  `mms hook` treats such a payload as no payload and no longer logs a
  traceback for it; this covers decoding only. An out-of-range escape such
  as `\U99999999` is no longer decoded: like any other `\X`, it keeps the `U`
  and the digits and loses the backslash.
- A running STM now checks an unchanged Toolgraph policy bundle again when the
  config's `toolgraph.agent_id`, `toolgraph.query_profile`,
  `exposure.profile` or `toolgraph.bundle_path` changes, at the next proxied
  call or advertisement build, instead of keeping the snapshot it had checked
  against the old values until the bundle file changed or STM restarted. Under
  `strict`, a bundle compiled for another agent or profile now denies proxied
  calls after such an edit, as it fails startup. A live `server_name_map` or
  `risk_penalty_scale` edit now rebinds the loaded bundle too; while the bundle
  is unchanged and valid, that rebind does not re-read it (#1609, issue #1586).
  **Behavior change**: after a live edit of one of those fields, a running
  STM applies the bundle check to the new values; under `strict` a bundle
  that no longer matches denies proxied calls without a restart.
- An LTM adapter owner task cancelled while idle now closes its MCP client
  contexts in its own task, as the upstream owners do. A SIGTERM or SIGINT
  cancels every task the server started, this owner included, and with a warm
  stdio LTM child the owner used to exit with the session still open: `stop()`
  logged `LTM adapter owner task already gone — abandoning open MCP client
  contexts` and the leaked-child sweep terminated the child. Measured with a
  real stdio child before the fix, that is what ended it; after it, the log
  shows the in-task close and the sweep, which still runs, terminates nothing
  (#1610, issue #1571). The close runs with the owner's own cancellation cleared, so
  anyio 4.16 does not re-raise it from the first cancel scope the close exits.
  While the close runs, new searches get `no_session` and lifecycle ops are
  refused at once; an RPC already in flight can fail as a transport error.
  Once the owner is gone, and unless the adapter is stopping, the next search
  can start a fresh session. Outside a shutdown the session also closes now:
  before, an owner cancelled this way left its session serving until the next
  lifecycle op abandoned it.
  **Behavior change**: on such a shutdown the LTM child is closed by its
  owner rather than terminated by the sweep, and the "abandoning open MCP
  client contexts" warning is gone; during the close, new searches return
  `no_session`.
- A proxy configuration that fails validation beside a very long
  `MEMTOMEM_STM_PROXY__…` variable name no longer ends `mms tune` or
  `mms stats` in a `RecursionError` traceback and, under `--json`, an empty
  stdout (#1611, issue #1595). The hint that names the variable behind a failure
  walks one level per `__` segment; where that runs out of stack, the failure
  is now reported without the hint. Reproduced with names of 20,000 and
  40,000 segments on Python 3.12. Other code that walks a name or a config
  entry that deep is unchanged.
  **Behavior change**: in that case both commands report the configuration
  error (without the variable hint) instead of a traceback.
- A `MEMTOMEM_STM_*` value whose JSON decodes to more than 100 levels of
  arrays and objects, or nests too deeply for the decoder, is now reported like any other
  value that cannot be decoded, instead of ending `mms` commands with a
  `RecursionError` traceback and, under `--json`, an empty stdout (#1598, issue
  #1590). The limit is fixed because the decoder's own limit moves with the
  Python version and stack size. Where `status`, `list`, `health`, `doctor` and
  the gateway commands read the environment the way the server starts, and the
  first value settings fails on is the too-deep one, they say "nested too
  deeply to parse" and name the candidate variables, never a value.
  The pair issue #1595 reports, two values each deeper than the limit, is
  refused value by value before any merge. Recursion while settings merges
  two sources is still not guarded. It has been reproduced with a very long
  variable name in the environment that overlaps, level for level, an
  `_env_file=` or a `proxy=` argument passed in code; the only `proxy=`
  argument `mms` passes sets `config_path`. A refused
  bare `MEMTOMEM_STM_PROXY` block drops its `config_path` with the rest; the
  commands that write the config then refuse to write (`config_env_rejected`,
  see the #1635 entry) instead of writing the default file.
  **Behavior change**: a value that decodes to more than 100 levels and used to
  be accepted is now refused, even under a key the config ignores. Commands
  that crashed on such a value now run as they do under any other undecodable
  one: a command that writes the config file, such as `remove`, now writes it
  when the too-deep value is a field variable such as
  `MEMTOMEM_STM_PROXY__METRICS`, and exits 1 without writing when it is the
  bare `MEMTOMEM_STM_PROXY` block (#1635). When the too-deep value is a
  `MEMTOMEM_STM_PROXY*` one and the rest of the environment builds, `mms hook`
  and the daemon now build with every `MEMTOMEM_STM_PROXY*` variable ignored,
  valid ones included, as for other undecodable proxy values. The server still
  refuses to start, now with a settings error instead of a `RecursionError`.
- `mms hook` sizes its outer backstop from the surfacing timeout the settings
  build, not from the text of `MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS`
  (#1588, issue #1573). The two could differ: with `MEMTOMEM_STM_SURFACING=null`
  beside `inf` the build used `3.0` while the backstop was infinite, and a
  timeout of 60 given in the `MEMTOMEM_STM_SURFACING` JSON, or under a
  lower-case variable name on POSIX, left the backstop at 12 seconds.
  **Behavior change**: the backstop follows those spellings, and a flat value
  that the build ignores no longer lengthens it. It now covers the surfacing
  call only, so its clock starts after the config load and compression. At
  expiry it requests cancellation; it is not a ceiling on the hook process.
- The response cache no longer serves a reply stored by a release whose
  cleaner wrote it differently (#1580, issue #1540). The cache key covers the
  cleaning and compression settings, not what the code does with them, and a
  hit is served before cleaning runs, so a row from the previous release kept
  returning its old text for as long as it stayed in the cache, and a row
  with no TTL has no time-based expiry. The cache key schema moves to v9,
  which empties the response cache on its first successful open after the
  upgrade; this retires replies 0.7.11 and earlier stored with markup removed
  across text blocks (#1538, issue #1531) or with a spurious truncation
  notice (#1536, issue #1530). `CONTRIBUTING.md`
  now says when a change must bump the schema again.
  **Behavior change**: the response cache starts empty once after upgrading;
  metrics and feedback stores are untouched. Stop every proxy of the previous
  release before starting the new one: one still running can write old-style
  rows after the purge, which the new release does not read but which count
  against `max_entries` until they are removed, and which a process of the
  previous release can still serve while they are valid.
- `mms gateway status` and `mms gateway explain` now read the configuration the
  way the server starts, with `MEMTOMEM_STM_*` environment values applied over
  the file (#1587, issue #1583). They used to validate the file as written, so an
  inherited `MEMTOMEM_STM_PROXY__TOOLGRAPH__ENABLED=false`, `__AGENT_ID`,
  `__BUNDLE_PATH` or `MEMTOMEM_STM_PROXY__EXPOSURE__PROFILE` was not in their
  answer. The environment is the command's own; a variable set only in an MCP
  client registration's `env` applies when the command is run with it.
  **Behavior change**: under such an environment both commands describe the
  overridden config. Their `--json` success documents gain `env_overrides` (the
  gateway fields the environment set) and `proxy_enabled`; `explain` also gains
  `toolgraph_enabled` and `profile`, and its human output says when either
  switch is off. `status` labels a valid bundle `validated:` rather than
  `active:` when the proxy is disabled. A `config_invalid` message for a failed
  validation now reads `invalid proxy config: N validation error(s): …`; a file
  that becomes unreadable between the command's two reads is
  `config_unreadable`; and a runtime configuration the server cannot start
  from is now `config_invalid`, with or without `--config`; that includes a
  `MEMTOMEM_STM_PROXY` value nested too deeply to parse (see the #1598
  entry). The bundle path is resolved as the
  server resolves it: one that cannot be expanded (unknown `~user`), holds a
  NUL or cannot be `stat`ed is reported as an invalid bundle (`status`) or
  `bundle_unreadable` (`explain`) instead of a traceback or a bundle the server
  would reject. `explain`'s `unknown_tool` message says "not in the bundle"
  rather than "not in the active bundle".
- An upstream connection's own cancellation no longer cuts a signalled
  shutdown short under anyio 4.16 (#1569, issue #1568). A SIGTERM or SIGINT cancels the
  upstream connection owner tasks, and anyio 4.16 raises that cancellation out
  of the owner's unwind. The owner stored it as its cleanup error and re-raised
  it into the server's teardown, which skipped the rest of the close sequence
  after the proxy manager stop (the leaked-child sweep still ran) and exited
  with status 1. A cleanup error that is only
  cancellation is now reported as a failed close (`ConnectionError`, logged at
  debug), as connection setup already does. So is any other cleanup failure
  that is not an `Exception`, such as a group mixing cancellation with a real
  error (#1608, issue #1572); a `KeyboardInterrupt` or `SystemExit`, bare or
  inside a group, still propagates. With anyio 4.15.1, which 0.7.11 locked,
  the signal-shutdown tests showed no such cleanup error, so their outcome is
  the same there; this release locks anyio 4.16.0 (#1563).
  **Behavior change**: under anyio 4.16, a signalled shutdown now runs the
  rest of the close sequence instead of exiting with status 1 from this
  cause; the failed close is logged at debug.
- `mms doctor`'s `hook daemon timeout` advice no longer names a deadline below
  the one it requires (#1593, issue #1577). The row printed the required deadline with 6
  significant digits, so a requirement such as `1234561.5` s was advised as
  `1.23456e+06`, and applying it brought the warning back. The detail and the
  exported variable now print the deadline exactly. A
  `--daemon-timeout-seconds` flag is advised with a value the hook keeps after it
  re-spells the flag to 15 significant digits: the nearest such value, or the next
  one up when the nearest is below the requirement. Above
  `1.79769313486231e+308`, where every such value reads back as infinity, the
  command is told to lower `surfacing.timeout_seconds` and run doctor again for a
  flag value.
  **Behavior change**: the row's detail and export advice change only for a
  deadline that 6 significant digits do not print exactly. The
  `--daemon-timeout-seconds` flag advice, which #1513 added in this release,
  is spelled with up to 15 significant digits and no exponent below `1e+15`
  (`1000000`, not `1e+06`). This entry does not change how the hook reads its
  flags; the daemon deadline it builds from them changes in the next entry
  (#1600).
- The hook's daemon deadline keeps its one-second grace above the surfacing
  deadline in the words its settings build reads (#1600, issue #1594). The grace
  was added before both deadlines were spelled with 15 significant digits, and
  each spelling rounds on its own, so the two could build slightly less than a
  second apart at any size (`3.004857197904855` left `0.99999999999999` s), and
  from about `1e14` s substantially less: a surfacing flag of
  `99999999999999.5` left 0.5 s, and `327321033192103.5` built both deadlines
  as `327321033192104`. The daemon
  deadline is now raised from the spelled surfacing deadline, to the next
  15-digit word up when the nearest one reads back short, and reads back above
  it, except beside `1.79769313486231e+308`, the largest word that reads back as
  finite, where the two stay equal. `mms hook install` writes the same daemon
  word the hook builds from those inputs.
  **Behavior change**: a daemon word raised to the grace can change in its last
  digit, either way, and a large one by more: `1e308` now installs
  `--daemon-timeout-seconds 1.00000000000001e+308` instead of `1e+308`; a
  surfacing deadline of `0.123456789012344` gives `1.12345678901235`, not
  `1.12345678901234`; one of `1.0020000000000049` gives `2.002`, not
  `2.00200000000001`. A configured daemon deadline whose own word already
  keeps the grace is written as that word, even where the old code wrote
  another (daemon `2.002` beside that surfacing deadline stays `2.002`).
- `mms doctor` no longer aborts with `OverflowError` when the surfacing deadline
  is above about `9e307` seconds (#1575, issue #1561). Rounding the hook deadline it
  requires up to 0.5 s doubled the value, which overflowed; a value that large
  is already whole and is now kept as it is.
  **Behavior change**: a run that reached the hook deadline check with such a
  deadline exited 1 before emitting any report; it now emits its normal
  report, including the `hook daemon timeout` row, and the exit code follows
  the checks as for any other report.
- The standalone daemon commands that `mms doctor` and `mms health` advise with
  `--config` now give the file to every letter-case spelling of
  `MEMTOMEM_STM_PROXY__CONFIG_PATH` in the environment (#1579, issue #1566).
  This builds on the next entry: 0.7.11 advised a bare `mms daemon start`
  without the file at all. Settings reads the variable case-insensitively, so an exported
  `memtomem_stm_proxy__config_path` naming another file could outrank the
  advised assignment in `sh` and `bash`, and the command then addressed the
  other file's daemon.
  **Behavior change**: on POSIX the command now starts with `env` and assigns
  the file to each differently-cased spelling the environment holds, followed
  by the canonical name (`env MEMTOMEM_STM_PROXY__CONFIG_PATH=<file> mms daemon start`
  when there is none).
  For a path that cannot be displayed safely, the note that no copy/paste hint
  is available is replaced by an instruction, in words and without the path,
  to run the command through `env` with each spelling set to the file given to
  `--config`. Windows output is unchanged.
- `mms doctor` and `mms health` run with `--config` now name that file in the
  daemon commands for the standalone daemon (#1558, issue #1504). The advised bare
  `mms daemon start` built from the environment alone, which can be a different
  daemon from the one looked up.
  **Behavior change**: on that route the `next:` lines and the daemon error text
  (`health --json` included) put a
  `MEMTOMEM_STM_PROXY__CONFIG_PATH=<file>` assignment, with the resolved path,
  before the command; a path that cannot be displayed safely is omitted. On
  Windows they say to set that variable to the file given to `--config` and
  print no path. The `--measure-ltm` warning that no daemon route exists now
  asks for a doctor rerun with that `--config` instead of naming
  `mms daemon start`. This entry does not change output for the hook's
  daemon or without `--config`; other entries in this release do (#1518,
  #1520, #1535, and #1625's doctor rerun without `--config`). On POSIX the command now
  goes through `env` and covers every letter-case spelling of the variable
  (#1579, the entry above).
- The docs no longer say that `mms import --from codex` writes the registry
  without `--apply`, or that a trusted project's `.codex/config.toml` is read
  only with `--allow-project-configs`: the preview reads it, and the flag is
  needed to apply a new entry from it. `SECURITY.md` and the CLI reference now
  name that file in the project-config gate (#1557).
  **Behavior change**: none external.
- `mms stats --all-time` no longer labels hook status counts all-time after
  a trim that one of the two rollups missed had put them out of step with
  the totals beside them (#1549, issue #1547). The status rollup
  (`proxy_metrics_hook_status_daily`, #1442) counted as all-time whenever its
  table and two triggers existed by name, so after a trim that one of the
  two rollups missed — its trigger dropped, or `proxy_metrics_daily` renamed —
  the schema rebuild restored every object and the status counts came out
  under `all_time` with more or fewer calls than the totals. The status
  counts now cover all time only while, for every day, server and tool, they
  add up to the hook calls the daily table counts, both status triggers
  are exactly as this version creates them, and the status table has every
  column the read uses; otherwise they cover the retained rows, as when the
  status rollup is missing (so a status table missing one of those columns
  no longer makes the totals unavailable). The rebuild now
  replaces a status trigger whose SQL is not this version's (a rename left
  the reset trigger on the old table, so a documented reset kept the status
  rows); it never rewrites the rows of an existing status table (a missing
  one is still created and seeded with `status not kept` rows, as before).
  Not detected: a status
  attributed wrongly, or misses that cancel out, within a bucket whose count
  still matches, and some edits to the status table's definition or values
  from outside STM. **Behavior change**: a database
  whose status rollup has drifted from the totals reports the status counts
  over the retained rows under `--all-time` (`hook_status.scope` is
  `retained` in `--json`, and a host's status line, where one is printed,
  says `(retained rows)`),
  including one stamped before this version, and a rebuild does not bring
  the all-time counts back.
- `mms stats --all-time` no longer reports a complete compression history in
  two cases where rows were known to be lost, or may have been, from the
  daily rollup (#1546, issue #1527). The **Incomplete
  before** line was shown only when a counted row predated the installation,
  so `--tool` or `--source` on rows recorded later, or a selection with no
  rows, hid a loss that had happened; it is now shown whenever the loss is
  not known to be 0. And when the rollup's trigger had been dropped and was
  re-created on the next schema rebuild, the loss count kept its earlier
  value (often 0), so the rows trimmed in between were lost silently. The
  rollup now counts as installed only when `proxy_metrics_daily`, its trigger
  exactly as this version creates it, and valid, consistent markers in
  `metrics_meta` are all there, as the progressive-reads rollup already
  requires (#1328). When part of it is missing or not this version's, the
  rebuild records the loss as unknown and moves the coverage boundary to the
  time of the rebuild, in a new marker, `rollup_complete_from`; a DB
  installed before that marker existed has none and is complete from its
  installation. Not detected: an older STM version re-creating a dropped
  trigger or daily table before this version sees the gap, and a copy of the
  trigger under another name. **Behavior change**: the coverage
  line can now appear under a filter or on an empty result where it did
  not; a damaged rollup reads as unavailable under `--all-time` until the
  schema is rebuilt (clear the stamp: `DELETE FROM metrics_meta WHERE key =
  'schema_fingerprint'`), where some damaged states were read as installed
  before; and a rebuild after any such damage records the loss as unknown,
  including where it used to keep a count.
- An MCP server registration's runtime policy now holds against a `null`
  parent block and against the field repeated under another letter case in
  the block's JSON (#1545, issue #1544), as the hook's flags already do (#1537).
  With `MEMTOMEM_STM_SURFACING=null` in the host's environment, a server
  registered with query hashing persisted raw query text and did not use the
  daemon; with `persist_query_text` repeated as `PERSIST_QUERY_TEXT` in that
  block's JSON, it persisted raw query text and its daemon configuration
  differed from the hook's, so the two did not share a daemon. `mms
  register` and `mms init` now also write the policy as
  `MEMTOMEM_STM_SERVER_FLAGS`, a JSON object of its three variables, and the
  server applies it as a settings layer; a daemon it spawns receives the
  same values. **Behavior change**: in a new registration the plain
  `MEMTOMEM_STM_SURFACING__USE_DAEMON`, `…__TIMEOUT_SECONDS` and
  `…__PERSIST_QUERY_TEXT` are kept for older releases but outranked, so
  editing one of them alone changes nothing. A
  `MEMTOMEM_STM_SERVER_FLAGS` that is not exactly those three keys, each
  once, with string values, stops the server with exit 1 and a line naming
  the variable. Registrations written before this version are not rewritten:
  they carry only the plain variables and behave as before.
- `stm_proxy_read_more` and `stm_proxy_select_chunks` continuations now
  carry the upstream text block's `annotations` and block `_meta`, as the
  first progressive, selective or hybrid response already did (#1539, issue #1529).
  Text an upstream addressed to `audience: ["assistant"]` no longer loses that
  hint from the second chunk on. The metadata is stored with the pending
  entry, in both pending stores, up to about 64 KiB of UTF-8 JSON (counted
  before the SDK serializes it, so approximate near the limit); larger metadata
  stays on the first response only, and its continuations go out without it
  as before. **Behavior change**: a structured
  continuation's frame now reserves room for that metadata, so it holds
  less content and a selection that fit before can return `budget_exceeded`;
  a read at or past the end carries none. With a SQLite pending store, a
  credential in that metadata now refuses the persistent write the way one
  in the text does: progressive falls back to passthrough (in structured
  delivery, to a truncation fitted to the budget when the passthrough would
  not fit), selective and hybrid to truncation. A present but invalid stored
  value is a delivery error that keeps the row. Responses without block
  metadata, and keys written before this version, are unchanged.
- `mms doctor`'s `env_overrides` row now says which daemon command its
  failing clause for doctor's environment alone describes, and names the
  one that starts the hook's daemon (#1535, issue #1524). When doctor takes the
  hook's daemon route for the one STM hook command it read and that
  command's build constructs, that clause says `plain mms daemon start`
  exits 1, and the next action adds `or start the hook's daemon as its
  command builds it: mms daemon start --hook-command claude` (the option
  #1518 added). The addition is left out when the command says
  `--no-daemon` and when doctor's config file is missing (the route is not
  decided). The row does not judge whether that start would succeed; the
  `ltm server` row reports what its probe found, such as an unusable
  discovery key or surfacing off.
  **Behavior change**: in that case the `env_overrides` row's clause and
  next action read as above; `--json` gains no field.
- A runtime flag of the `mms hook` command (`--surfacing-timeout-seconds`,
  `--daemon-timeout-seconds`, `--[no-]persist-query-text`, `--use-daemon` /
  `--no-daemon`) is no longer outranked by another letter-case spelling of
  its variable later in the environment (#1534, issue #1503), such as
  `memtomem_stm_surfacing__persist_query_text=true` against
  `--no-persist-query-text`. The hook applies the flag over what the
  environment gives the same setting (see the entry for issue #1537 below
  for how), and a daemon it spawns, `mms daemon … --hook-command claude` and
  `mms doctor`'s build of the hook's configuration read the same values.
  **Behavior change**: where such a spelling outranked a flag, the hook, the
  daemon it spawns and doctor now use the flag's value, and when that build
  succeeds and doctor takes the hook's daemon route, doctor's timeout advice
  names the command's flag instead of an export.
  A case variant of the field in the block's JSON and a `null` block are
  covered by the entry for issue #1537 below.
- A runtime flag of the `mms hook` command is no longer outranked by the
  field repeated under another letter case in its block's JSON
  (`MEMTOMEM_STM_SURFACING='{"timeout_seconds": 1, "TIMEOUT_SECONDS": 9}'`)
  or dropped by a `null` block (`MEMTOMEM_STM_HOOK=null`) (#1543, issue #1537). With
  `MEMTOMEM_STM_SURFACING=null`, `--no-persist-query-text` was read as
  `persist_query_text` true. The hook now applies its flags while it builds
  its settings, over what the environment gives the same field, instead of
  setting variables in its environment; a `null` block still hides its other
  variables, and a block that is not a JSON object still fails the build. A
  daemon the hook or `mms daemon start --hook-command claude` spawns
  receives the flags in its environment as `MEMTOMEM_STM_HOOK_FLAGS`, which
  only `mms daemon run --detached` reads; a value that is not a JSON object
  of the flags' variables with string values ends that run with exit 1 and a
  stderr line naming the variable (discarded for a spawned daemon), and a
  spawn without flags passes none on. `mms doctor`'s build of the hook's
  configuration applies them the same way, and when that build succeeds and
  doctor takes the hook's daemon route, its timeout advice names the
  command's flag whenever the command sets that deadline. When the command's
  own value is the one rejected, the hint of the hook's build, in its log
  line and in doctor's `env_overrides` row, names the flag's variable for
  that error, not a block above it that set nothing there. **Behavior
  change**: where one of those forms outranked a flag, the hook, its daemon and doctor now use the
  flag's value; the hook no longer sets the flags' variables in its
  environment, so a process it starts other than the daemon (the LTM server)
  no longer sees them. An MCP server registration written before this release
  carries its policy only as plain variables, so under one of those forms the
  server can build a daemon configuration other than the hook's; a new
  registration carries `MEMTOMEM_STM_SERVER_FLAGS` (see the #1545 entry).
- The look-alike test of `mms hook install`, `mms hook uninstall`,
  `mms doctor` and `mms daemon … --hook-command claude` now reads a hook
  handler's words in time linear in the line's length (#1533, issue #1498). For a
  line the cheaper candidate test does not name, it read the words of the
  whole line with `shlex`, whose cost is quadratic in a word's length: a
  handler `echo ` + 160,000 × `x` took about 0.34 s per scan (macOS,
  CPython 3.14.7), and install and uninstall scan twice. The words are read
  the way `shlex` reads them, so the same handlers are named as before.
- Cleaning no longer removes markup as one element across two upstream text
  blocks (#1538, issue #1531). When a response's text blocks carry no
  metadata they are joined and cleaned as one string, so a tag or a
  `<script>`/`<style>` element that opened in one block and closed in a
  later one was removed together with the text of both blocks between them:
  `Intro <style>Release notes` and `Rollback instructions</style> end` were
  delivered as `Intro  end`. Line-ending normalization and markup removal now
  read one block at a time; code-fence and generic protection, duplicate
  paragraph removal, link-flood collapse and blank-line normalization still
  read the joined text, so a fence split across blocks stays protected as
  before. **Behavior change**: such a reply now keeps that text
  (`Intro Release notes` / `Rollback instructions end`), and a block ending
  in a lone `\r` now ends its own line instead of merging with the newline
  that joins it to the next block; any other reply is unchanged. Replies the
  response cache stored under the old cleaner are purged on its first
  successful open after the upgrade (cache key schema v9, issue #1540).
- `mms hook install` and `mms hook uninstall` no longer manage a Claude Code
  handler whose `shell` field is present and anything but `"bash"` (#1532, issue
  #1497). Install writes a POSIX line; with `"shell": "powershell"`
  PowerShell reads it, yet install used to read settings from that line,
  rewrite it and keep the `shell` field, and uninstall deleted it. Such a
  handler (any other `shell` value, `null` included) is now left in place,
  and named as a look-alike when its command looks like STM's hook, as
  `mms doctor` already treated it. Codex
  handlers are unchanged: what Codex does with a `shell` key is not
  established. **Behavior change**: a Claude Code handler install wrote, to
  which a `shell` other than `"bash"` was added by hand, is no longer
  refreshed or removed; install refreshes the handler it does own, or adds
  one beside it when it owns none.
- The `max_upstream_chars` guard no longer reports an oversized payload when
  no text was cut (#1536, issue #1530). A text block that exactly filled the cap
  followed by an empty text block used to get the "response truncated …
  upstream returned an oversized payload" notice appended to the joined
  text, and a truncation warning in the log; the guard now fires only when
  a block with text loses some or all of it. **Behavior change**: such a
  reply is now delivered without that notice and no longer logs the
  warning; a reply that really is cut is unchanged, except that the next
  entry adds a newline to its joined text, before cleaning, when an empty
  block sits at the cap. Replies the response
  cache stored with that notice are purged on its first successful open
  after the upgrade (cache key schema v9, issue #1540).
- An empty text block now shapes the same whether or not the text blocks
  before it exactly filled `max_upstream_chars` (#1630, issue #1541). Below the
  cap an empty block was kept and the `"\n"` join gave it a separator; with
  the cap exactly full it was skipped, so `["abc", ""]` shaped to `abc\n`
  under a cap of 10 and to `abc` under a cap of 3 (0.7.11 also appended the
  truncation notice there; see the entry above). It is now kept in both
  cases; no notice or warning is added, and a block with text after the cap
  is still cut as before. **Behavior change**: only for a reply whose text
  blocks reach the cap exactly and continue with an empty block, the joined
  text, before cleaning, gains one newline per such block, and the sizes
  recorded and shown from it (`original_chars`, on an upstream error also
  `compressed_chars`, and the auto-index footer) count them, as they
  already did below the cap.
- `mms doctor`'s `env_overrides` row no longer says the hook degrades when
  the registered hook command's options shadow the invalid variable (#1517,
  issue #1506). When doctor reads exactly one STM hook command `mms hook install`
  owns, the row now reports two builds, each with its own consequence and the
  variables its own error implicates: the command's options over doctor's
  environment (when the `ltm server` check runs, the build doctor decides the
  hook-daemon route with) and doctor's environment alone (what `mms daemon
  start` from it builds). When the command's build warns (it fails, or
  ignores an invalid `MEMTOMEM_STM_PROXY*`), the next action points to that
  command's options, named by its location, or the variables its build
  reads, then a rerun of doctor. **Behavior change**: in that case the
  row's text changes; an invalid ambient value one of the command's four
  options overrides is still a WARN, now attributed to `mms daemon start`
  rather than to the hook; and a hook build that only the command's options
  break (such as #1508's extreme deadline) now WARNs where the row passed.
  Without such a command (none, several, unreadable, Windows, or a settings
  error) the row is unchanged.
- A proxied call whose upstream reply fails the MCP SDK's result checks is now
  recorded with the `protocol` error category instead of `programming`
  (#1525, issue #1131). The checks matched are a reply outside the negotiated schema
  (for example a list `structuredContent`, or `resultType: "input_required"`
  on a 2025-11-25 connection), an `InputRequiredResult` on a 2026-07-28
  connection (valid there, but STM cannot relay it yet), a result that
  breaks the tool's own `outputSchema` or omits the structured content it
  declares, and an `outputSchema` the SDK cannot resolve. A failure these
  checks do not match keeps the category it had before. Such a call is
  still not retried, and it now resets the circuit breaker's failure count,
  since a reply arrived. **Behavior change**: tool health counts
  `programming` rows as calls but not as errors; these rows now count as
  upstream errors too.
  Health is evaluated at proxy startup, so once a tool that keeps sending
  such replies crosses the health thresholds, the `strict` exposure profile
  withholds it on a later startup and `review` gives it a risk penalty. Known
  limit: a malformed `tools/list` reply to the SDK's output-schema refresh
  during the call is still `programming`.
- `mms doctor --measure-ltm` no longer advises `mms daemon start` when the
  daemon discovery key (`stm-discovery.key` under `data_dir`) cannot be used
  (#1520, issue #1519). `start` reads the same key and exits 1 on it. The
  `ltm measurement` row read the key error as a daemon that was not running.
  **Behavior change**: with an unusable key, that row's detail is
  `--measure-ltm result unavailable: the daemon discovery key cannot be used
  (see the ltm server row)` and its next action is the command the
  `ltm server` row names: `mms daemon status`, or `mms daemon status
  --hook-command claude` when doctor reads exactly one STM hook command and
  takes the hook's daemon route. On the daemon route, `surfacing.ltm_server`
  in `doctor --json` and `health --json` gains a `discovery_key_unusable`
  field, `true` only for this case.
- `mms hook install` no longer drops the runtime settings of a second hook
  handler it manages in Claude Code or Codex (#1516, issue #1470). Install merges every
  handler it owns there into one and carried the settings of the first one
  over, so a later handler's daemon mode, deadlines or query-text setting were
  replaced with nothing said. **Behavior change**: when two or more owned
  handlers differ in a setting install would carry over, install now exits
  non-zero, with or without `--apply`, leaves the host config unchanged and
  makes no backup.
  The error names the handlers' locations and the settings they differ in.
  `--daemon` / `--no-daemon` and `--surfacing-timeout` resolve a difference in
  their own setting (a surfacing difference can also be a daemon-deadline
  difference, which no option sets), `--inherit-runtime-env` writes one
  handler without settings, and removing all but one handler by hand works
  for any case. A handler without setting words (what 0.1.29–0.1.38 and
  `--inherit-runtime-env` write) differs from one with them. Cursor and Kimi
  keep the further handlers as they are and are unchanged.
- `mms doctor`'s `mms daemon start` / `status` / `restart` advice for the
  hook's daemon now names a command that acts on that daemon (#1518, issue #1515). Since
  #1494 doctor looks the hook's daemon up with the registered Claude Code hook
  command's options laid over its environment, and two of them enter the
  daemon fingerprint, so the bare commands, which build from the shell's
  environment alone, could address another daemon (a default install writes
  `--no-persist-query-text`). `mms daemon start`, `stop`, `status` and
  `restart` accept a new `--hook-command claude`: it reads the STM hook command
  `mms hook install --host claude` wrote, applies its options to the
  command's settings builds as the hook does (a daemon it starts receives
  them at launch, as `MEMTOMEM_STM_HOOK_FLAGS`; issue #1537), and exits 1
  when there is not exactly one such command, or on Windows. The hints
  those subcommands print during such a run name the option too, and none
  suggests `stop --all`, which targets every daemon under `data_dir`, the
  hook's own included.
  **Behavior change**: when doctor reads exactly one such command and
  takes the hook's daemon route, the next action of the `ltm server` (`ltm`),
  `ltm measurement` and `surfacing outcomes` rows, and the `ltm` row's
  "run `mms daemon status`" detail, name `mms daemon <subcommand>
  --hook-command claude`. Known limit: doctor and the option both build from
  the shell's environment plus the command's options; a hook Claude Code runs
  with a different environment, working directory or STM version can still
  use another daemon.
- `mms doctor` now applies the registered hook command's flag words to its
  own environment the way the hook does (#1512, issue #1508). 0.7.11's doctor
  parsed the words into settings and formatted those back, and the round
  trip is not exact. A deadline too large to write back as a finite number
  (a hand-edited `1.7976931348623157e+308`, which `mms hook install` does not
  write) was dropped, while the hook keeps it and then fails to build its
  configuration. A surfacing deadline whose 15-digit form rounds moved the
  daemon deadline by its last digit. **Behavior change**: with such an
  extreme deadline in either slot, doctor's build of the hook's
  configuration now fails as the hook's does, so the `ltm server` row (`ltm`
  in `--json`) no longer reports the hook's daemon and falls back to the
  standalone view, as when the hook's daemon is off. With a rounding
  surfacing deadline, when doctor takes the hook's daemon route, the timeout
  checks read the hook's own daemon deadline. The `env_overrides` row now
  reports such a failure (#1517, issue #1506).
- `mms doctor`'s advice no longer asks to export an environment variable or
  to set a setting that the registered Claude Code hook command's options
  override (#1513, issue #1505). **Behavior change**: when doctor reads exactly one STM
  hook command that `mms hook install` owns, the text of up to three rows
  changes in these cases, and only these. With `--measure-ltm`, a command whose
  `--no-daemon` decided the route (doctor's build of the hook's
  configuration succeeded) and the standalone daemon route off, both the
  detail and the next action of the `ltm measurement` row change: the
  detail says that flag decided the route, and the action asks to replace
  it in the command at its location, instead of "set hook.use_daemon back to
  true"; with the standalone daemon route on, the row describes that route as
  before. The `surfacing timeout` and `hook daemon timeout` rows, on the
  hook's daemon route and when they WARN that the deadline is too small, ask
  to set `--surfacing-timeout-seconds` /
  `--daemon-timeout-seconds` in the command when the value in effect is the
  command's, instead of an `export` the command's timeout options override.
  The advice names the handler's location and flags, never their values;
  `--json` gains no field. Later entries in this release narrow what this
  one left as limits: the `mms daemon start` / `status` / `restart` advice for
  the hook's daemon now names `--hook-command claude`, which builds as the hook
  command does (#1518, #1535); a case-equivalent spelling no longer outranks
  the command's flag (#1534); and the `use_daemon` advice names every
  spelling that sets it (#1625, #1642). #1518's own limit stays: a hook
  Claude Code runs with a different environment, working directory or STM
  version can still use another daemon.

## [0.7.11] — 2026-11-24

### Upgrade notes

- **`mms hook install` and `uninstall` now act only on handlers in the form
  install writes.** The test is the handler's shape, not who wrote it: the
  place, fields and exact command text a release of install writes, in the
  container install writes to (for
  Kimi, an entry on `PostToolUse`), with `"type": "command"` and no `args`
  (Claude Code, Codex), and with `memtomem-stm hook --host <host>`, bare or
  after `uv run --directory <absolute dir>`, followed by nothing or by
  install's own setting words. A hand-written `mms hook --host claude`, an
  `env MEMTOMEM_STM_…` prefix, a path to the executable, reordered flags and
  similar handlers are left in place, and so is a handler with an `args` key
  that 0.7.10's install refreshed (it kept the key): `install --apply` adds
  its own handler beside such a line, so both stay registered, and uninstall
  leaves it. Both
  commands name the location of a line they recognize as a look-alike, a
  heuristic that can miss some spellings; remove such a line by hand if it
  should not stay (#1475, #1481, #1489, #1499, #1500).
- **The hook and the daemon keep running when only a
  `MEMTOMEM_STM_PROXY*` variable is invalid.** They then run with every
  `MEMTOMEM_STM_PROXY*` variable ignored, valid ones included, log a warning
  each time they load the configuration, and the hook records no metrics
  rows. The daemon and the `mms daemon` subcommands no longer exit 1 there.
  Because a valid proxy variable such as the consumer model is also ignored,
  a daemon started in that state can show as foreign in `mms daemon status`
  once the variable is fixed. `mms doctor`'s `env_overrides` row says, for
  doctor's own environment, when this applies (#1482).
- **The hook's daemon mode follows `hook.use_daemon` as the settings read
  it.** A nested `MEMTOMEM_STM_HOOK='{"use_daemon": false}'` or an
  other-case spelling now turns the daemon off for a hook command that
  carries neither `--use-daemon` nor `--no-daemon`; a command with either
  flag follows the flag (#1501). 0.7.10 ignored those forms, so such a hook
  surfaced through the daemon; it now takes the cold in-process route, which
  can return no memories when LTM starts slower than the hook's deadline.
  Add `--use-daemon` to the command, or remove the setting, to keep the
  daemon. Since 0.1.40, `mms hook install` writes one of the two flags
  unless given `--inherit-runtime-env`; a hook installed by 0.1.29–0.1.38
  and not reinstalled since has neither.
- **`mms doctor` describes the daemon the hook would use.** When the hook
  would use the daemon, the `ltm` row, `--measure-ltm` and the surfacing
  checks are built from the configuration a bare `mms hook` builds in
  doctor's environment, so `--config` no longer steers them (#1491). When
  Claude Code's user settings hold exactly one handler in install's form,
  with no `shell` or a Bash one, and nothing else that install's look-alike
  heuristic says may run STM's hook (not on Windows), doctor also applies
  that command's options, and a `--no-daemon` handler sends these checks to
  the standalone view, where `--config` still applies (#1502); with
  `surfacing.use_daemon` off there, doctor probes LTM directly and
  `--measure-ltm` warns instead of measuring a daemon. So the rows
  doctor emits can differ from 0.7.10's on the same machine, and so can its
  exit status: a check that now reaches a daemon 0.7.10 missed can FAIL,
  and any FAIL exits 1. The #1491 and #1502 entries below say how. A proxy
  variable the hook recovers from no longer shows in the `ltm` row on the
  hook's route; `env_overrides` reports it, and `config_schema`, which
  validates the proxy configuration resolved from `--config`, reports it
  only if it fails there. `env_overrides` reads doctor's environment without
  the registered command's options, so it can disagree with the `ltm` row
  about whether the hook recovers. The `ltm` row's detail, in the text output and in
  `--json`, now ends with the route doctor chose and what it chose it from,
  and `--json` gains `surfacing.hook_view`.
- **A signalled shutdown that reaches its normal exit with its close
  sequence cut short exits 1.** 0.7.10 exited 0 there, without the
  "teardown did not run to the end" warning (#1465); the watchdog's exit
  and a second signal's `128 +` the signal number are unchanged. While the
  watchdog is armed, the close sequence is also shielded from the SDK's
  cancelled scopes: on the build with #1465 and without the shield, SIGINT
  sent as soon as the client wrote `notifications/initialized` cut 11 of 20
  local shutdowns short, and 0 of 20 with it (#1478).
- **`otlp.enabled=true` without `requests` installed is refused at
  validation**, naming `requests`, instead of failing when the exporter
  starts (#1493).
- **The metrics DB gains the `proxy_cache_daily` table** the first time
  this version opens it for writing (the MCP server, `mms tune` or `mms
  hook`), and rebuilds its schema stamp. After an older version sharing the
  DB re-stamps it, the next such open restores the stamp and keeps the
  table's rows; `mms stats` only reads. The table is never pruned, and a
  proxy with cache counts waiting writes them every 30 seconds even when it
  has no new metrics row. `mms stats` gains a
  `Proxy / Cache` block (`cache` in `--json`), counted with the corrected
  accounting of #1474 from the start (#1466). The cache hit rate `stm_admin`
  `proxy_stats` reports can change for calls whose cache eligibility
  changed while they ran (#1474).
- **Some text output reads differently** for scripts that parse it: `mms
  hook install` adds a line when the hook it writes is bound to a project
  (#1464); the detail of `mms doctor`'s `hook registration` row, also in
  `checks[].detail` of `--json` (#1462); `mms daemon status` says `no
  (hook.use_daemon is false)` (#1501); `mms doctor --measure-ltm`'s warning
  when no daemon is measured is split by cause (#1491, #1501); the OTLP
  validation message (#1493).

### Added

- `mms stats` reports response-cache savings (#1466, issue #1329). The proxy used to
  keep cache hits, misses and unstorable misses in memory only, with no server
  or tool, so `mms stats` could not see them. Each proxy process now also
  counts them per UTC day, server and tool, together with the characters
  served from cache, and writes them into a new never-pruned
  `proxy_cache_daily` table in the metrics DB, best-effort, with its next
  metrics row, every 30 seconds while counts are waiting, and during an
  orderly MCP server stop; the cache hit path itself does no database write. A new `Proxy / Cache` block (`cache` in `--json`) shows hits, misses,
  unstorable misses, the hit rate over storable lookups (the `stm_admin`
  `proxy_stats` formula; `n/a`/`null` when there are none) and the
  characters served, with the date coverage starts; `--tool` filters it and
  `--source hook` omits it. A killed process loses the counts buffered since
  its last successful write, older STM versions sharing the DB write none,
  and a miss and its
  unstorable outcome can land on adjacent UTC days. **Behavior change**:
  `mms stats` gains the block and the `cache` key; the metrics DB gains one
  table, so this version's first open rebuilds the schema stamp (and does
  again after an older version sharing the DB re-stamps it).

### Changed

- The package declares `anyio>=4.9` and `pydantic-core`, which STM imports
  directly and which were installed only because other dependencies require
  them (#1488, #1490). The wheel's `Requires-Dist` gains both. The `anyio`
  floor is the one `mcp` declares on Python < 3.14 and `pydantic-core` has
  none, so the locked versions are unchanged.
- `mms hook` and the surfacing daemon keep running when only a
  `MEMTOMEM_STM_PROXY*` variable is invalid (#1482, issue #847). Compression,
  surfacing and the daemon need only the `surfacing`, `hook` and `daemon`
  settings (the hook reads `proxy` just for its metrics database), yet one
  invalid proxy variable (an override naming an upstream server the config
  file does not declare, a `MEMTOMEM_STM_PROXY` value settings cannot decode,
  an out-of-range proxy field) failed their whole configuration: the hook
  passed every tool output through, and the daemon and the `mms daemon`
  subcommands exited 1. When the configuration fails, they now build it once
  more without any `MEMTOMEM_STM_PROXY*` variable. If that succeeds, they run
  with proxy settings at their defaults and log a warning each time they load
  the configuration (once per hook call; `mms daemon restart` loads it three
  times). The warning names the variable unless its value could not be
  decoded at all, and a detached daemon writes it to its log file unless
  `MEMTOMEM_STM_LOG_LEVEL` is `ERROR` or higher. An invalid variable outside
  `proxy` fails as before. `mms doctor`'s `env_overrides` row says which case
  applies. Doctor's LTM row keeps strict validation when the hook's daemon is
  off; with it on, the row uses the hook's build, so a proxy-only failure the
  hook recovers from no longer shows there (see the `mms doctor` entry under
  Fixed, #1485). **Behavior change**: when only a `MEMTOMEM_STM_PROXY*`
  variable is invalid, the hook compresses and surfaces again and the daemon
  starts. These paths ignore every `MEMTOMEM_STM_PROXY*` variable, valid ones
  included, so `MEMTOMEM_STM_PROXY__CONSUMER_MODEL` no longer reaches
  surfacing, and the hook records no metrics rows, because the metrics
  database path is a proxy setting. Fixing the variable can change the
  daemon's identity (when it restores a consumer model), so a daemon started
  in the meantime shows as foreign in `mms daemon status`, which says how to
  stop it on that platform. `mms hook install`, `mms register` and the MCP
  server keep validating the proxy settings strictly against the config file
  they resolve.
- `mms hook install` says when the user-scope hook it writes is bound to a
  project (#1464, issue #1379). When the nearest `pyproject.toml` (the current
  directory or one of its four parents) lists `memtomem-stm` as a dependency,
  install writes `uv run --directory <project> memtomem-stm hook …` into a
  config every project shares, so every hook call runs from that project's
  environment. The output now names the project and how to get the bare
  launcher instead, in the preview, after `--apply`, and when the hook is
  already installed. STM's own source checkout (a `memtomem-stm` project with
  `src/memtomem_stm/__init__.py`) and directories where no such file is found
  get no notice; a project that is only named `memtomem-stm` does. **Behavior
  change**: one more line of install output in those cases; the written
  command is unchanged.

### Fixed

- The `otlp` extra declares `requests` and `opentelemetry-api`, which STM's OTLP
  exporter imports directly, and config validation now also checks that
  `requests` can be found (#1493, issue #1486). Both were previously installed
  only as transitive dependencies; the lock keeps the versions of both that
  0.7.10 locked. Validation used to check only the SDK and the HTTP exporter, so an
  install without `requests` passed it and then failed when the exporter
  started.
  **Behavior change**: with `otlp.enabled=true` and `requests` missing, STM
  now refuses the configuration at validation, naming `requests` and the
  install command, instead of raising an import error at startup. The message
  now reads "required OTLP modules could not be found" in place of "the
  OpenTelemetry packages are not installed".
- `mms doctor`'s `ltm` row looks the hook's daemon up under the
  configuration a bare `mms hook` builds in doctor's environment, rather than
  under one built from doctor's `--config` (#1491, issue #1485). A daemon is
  looked up by a fingerprint of the configuration it started with, and the hook
  builds from the environment alone and, since #1482, without an invalid
  `MEMTOMEM_STM_PROXY*` variable. Under such a variable, a
  `MEMTOMEM_STM_PROXY__CONSUMER_MODEL` (which the hook then drops) made doctor
  report a running daemon as unreachable, and without a `--config` file that
  builds, the row reported the configuration error without probing. When the
  hook would use the daemon (`hook.use_daemon` true, read as the hook reads
  it), doctor's surfacing checks now use the
  configuration the hook builds in doctor's environment. That covers the `ltm`
  row, the measurement, the feedback database and the RRF, profile and timeout
  checks. **Behavior change**: on that route `--config` no longer steers those
  checks, and a broken proxy variable the hook recovers from (nothing outside
  `proxy` is invalid) drops out of the `ltm` row on that route. Doctor's
  proxy checks still see it: `env_overrides` reports it, and `config_schema`,
  which validates the proxy configuration resolved from `--config`, reports
  it if it fails there. `env_overrides` reads doctor's environment without
  the registered command's options (issue #1494 entry), so it can disagree
  with the `ltm` row about whether the hook recovers. Which forms of the setting the hook reads is the
  subject of the issue #1495 entry. `mms health`, and doctor with the hook's
  daemon off, keep the standalone view built from `--config`. Known limit:
  doctor sees its own environment, not the host's, and reads the options
  registered on the hook command, which also change the daemon's
  fingerprint, only in the case the next entry (issue #1494) describes.
  Outside that case, doctor finds the hook's daemon only when its own
  environment builds the same fingerprint. The usual mismatch is
  `--no-persist-query-text`, which `mms hook install` writes unless the
  existing command says otherwise, while the settings default to persisting
  query text: for such a hook, doctor's environment also needs
  `MEMTOMEM_STM_SURFACING__PERSIST_QUERY_TEXT=false`, and the other inputs of
  the fingerprint have to match as well. `--no-daemon` and the timeout
  options are not read either there. So next to such a hook installed with `--no-daemon`,
  with a standalone `surfacing.use_daemon` daemon and `hook.use_daemon` true
  in doctor's environment, doctor looks under the bare hook's fingerprint,
  not the `--config` one.
- `mms doctor`'s `ltm` row reads the hook command `mms hook install` wrote
  into Claude Code's user settings before it looks the hook's daemon up
  (#1502, issue #1494). The hook applies that command's runtime options over its
  environment, and two of them change the daemon's fingerprint: install
  writes `--no-persist-query-text`, while the settings default to persisting
  query text. 0.7.10's doctor ignored the registered command: it looked a
  daemon up under its `--config` build whenever that build had
  `surfacing.use_daemon` or `hook.use_daemon` (default true) on, so it
  missed the daemon of an ordinarily installed hook and did not follow a
  `--no-daemon` registration. Doctor now reads the
  file `mms hook install --host claude` writes. It acts only when that file
  holds exactly one handler install owns (the rule of #1499) and nothing
  else that may run STM's hook. Then doctor builds the hook's configuration
  with that command's settings applied as the hook applies its flags
  (`--use-daemon`/`--no-daemon`, `--surfacing-timeout-seconds`,
  `--daemon-timeout-seconds` and `--[no-]persist-query-text`), without
  setting them in its own environment, and routes on the command's
  `--use-daemon`/`--no-daemon` when it has one, as the hook does (issue
  #1495 entry). The standalone route's build does not see them. In any
  other case doctor keeps the view from its own environment alone: no
  owned handler, several, a handler install does not own that may
  still run the hook (a hand-written `mms hook --host claude`, an
  `env MEMTOMEM_STM_…` prefix, exec-form `args`), a handler with a non-Bash
  `shell`, an unreadable settings file, or any handler on Windows. The row
  now ends with the route it chose (noting when surfacing is disabled and
  nothing was probed) and what doctor chose it from, naming the handler's location
  (`hooks.PostToolUse[i].hooks[j]`), never its text. Handlers that may run
  STM's hook are found with the look-alike test `mms hook install` uses,
  except that one `mms hook` would not run as the bridge (`--help`, a
  subcommand) is left out. One behind a wrapper script or spelled with shell
  syntax can be missed. Some handlers that cannot run the hook (a comment,
  an exec-form `--help` with a quoted argument) are counted anyway, and then
  doctor falls back to its own environment.
  **Behavior change**: with an installed hook, the `ltm` row,
  `--measure-ltm` and the timeout checks describe the daemon the hook's
  options select. A `--no-daemon` hook sends them to the standalone route or
  the direct LTM route: with `surfacing.use_daemon` off, doctor probes LTM
  directly where 0.7.10 probed a daemon, and `--measure-ltm` warns that it
  needs a daemon instead of measuring. The row's detail gains that note. Not covered:
  Claude Code project, local and managed settings, other hosts' hook
  configurations, and the host's own environment. The `--measure-ltm`,
  timeout and `mms daemon status` advice still names commands that run in
  doctor's environment (issue #1505).
- `mms hook install` and `mms hook uninstall` now manage only the handlers
  install writes (#1475, #1481, #1489, #1499, #1500, issues #1453, #1460,
  #1461, #1476, #1483, #1484).
  They used to decide whether a handler was STM's hook by reading its command the way
  a shell might: any entry-point name followed by `hook`, alone or behind
  `env MEMTOMEM_STM_*=…` or `uv run`. That reading took over lines that do
  not run the hook (`mms hook uninstall`, `uv run --help mms hook`,
  `OTHER=/mms hook`), lines a shell reads differently (a `#` comment, `$VAR`,
  a glob, a here-string: for `mms hook --host # --persist-query-text` install
  wrote `--persist-query-text` into the replacement, a flag the shell never
  passed), a quoted executable whose PowerShell reading was never measured
  (`"mms" hook`),
  and a Kimi entry registered on another event, which install moved to
  `PostToolUse` and uninstall deleted. It also read a setting the hook does
  not: `env MEMTOMEM_STM_SURFACING__USE_DAEMON=false mms hook` turned the
  daemon off in the replacement. A handler is now install's own only in the
  form install writes: in the container install writes to (for Kimi, an entry
  whose `event` is `PostToolUse`), with `"type": "command"` and no `args`
  (Claude Code, Codex), and with the command
  `memtomem-stm hook --host <that host>`, bare or after
  `uv run --directory <absolute dir>`, followed by nothing or by install's six
  runtime-setting words, spelled as install spells it. Every command a release
  of install has written has that form, including one written with a
  non-finite deadline (#1492). The command must have install's
  words, in install's order and in `shlex.join`'s spelling; only the
  directory and the two deadlines are read from it, as text (`9.0` passes
  where install writes `9`). No shell is modelled, so the rule is the same
  on every platform. Install now reads the host file
  once, so the settings it carries over and the handler it replaces come from
  the same version of the file. Those settings are read from the handler's
  setting words as the hook applies them.
  **Behavior change**: these commands leave in place handlers they used to
  update or remove: `mms hook …` and `memtomem-stm-proxy hook …` (including
  the manual registration `mms hook --host claude`), a path to the executable,
  an `env MEMTOMEM_STM_…` prefix (its settings are no longer turned into
  flags), a quoted name, a
  `--directory` quoted another way than install quotes it (`"/a b"`), flags
  added, left out or in another order, another
  host's `--host`, a relative `uv run --directory`, other spacing, a handler
  with `args` or without `"type": "command"`, and a Kimi entry on another
  event. Install adds its own handler beside such a line and reads no setting
  from it; uninstall leaves it. Both name the location of such a line when
  their look-alike test recognizes it (a heuristic), and install's preview
  now does so above the block it would write. Remove the old line by hand if
  it should not stay registered. `--surfacing-timeout` and `--daemon` /
  `--no-daemon` still set the surfacing deadline and the daemon mode over
  any setting carried over from an owned handler; a
  custom daemon deadline or `--persist-query-text` has no install option and
  is edited into the written command by hand, which install then keeps.
- `mms hook` decides whether to use the daemon from `hook.use_daemon` as the
  settings read it, rather than from a raw read of
  `MEMTOMEM_STM_HOOK__USE_DAEMON` alone (#1501, issue #1495). The settings also accept
  the nested form (`MEMTOMEM_STM_HOOK='{"use_daemon": false}'`) and any letter
  case of either variable; those forms turned `hook.use_daemon` off for
  `mms daemon status` while the hook kept surfacing through the daemon and
  spawning it. An
  explicit `--use-daemon` or `--no-daemon` on the hook command decides the
  route directly: it reaches the settings through one exact variable, which a
  case-equivalent spelling elsewhere in the environment can outrank. Doctor
  follows the same setting, and when its environment-only build of the
  hook's configuration fails on a variable outside `proxy` (in the hook, such
  a failure passes every call through; doctor's build uses its own
  environment, with the registered command's flags when it reads them, issue
  #1494 entry, so it can differ from the host's), doctor falls back to the
  view of its own `--config` build, which carries no hook flags, and
  reports that build's error if it fails too.
  `mms daemon status` says `no (hook.use_daemon is false)` instead of `no
  (opted out via MEMTOMEM_STM_HOOK__USE_DAEMON=0)`, and the `--measure-ltm`
  warning names `hook.use_daemon` as well as `surfacing.use_daemon=true`,
  which was all 0.7.10's warning named. **Behavior change**: a nested or
  other-case `use_daemon` false in the hook's environment now keeps a hook
  command with neither flag off the daemon, with no auto-spawn; a command
  carrying either flag follows the flag, as it did before. `mms hook install`
  writes one: on a first install from the installer's own `hook.use_daemon`
  (`--use-daemon` by default), on a reinstall the existing command's, unless
  `--daemon`, `--no-daemon` or `--inherit-runtime-env` says otherwise.
  Doctor, which reads its own environment and not the command (outside
  the case the issue #1494 entry covers), then takes
  for its `ltm` row the standalone view built from
  `--config` (the direct probe, or the `surfacing.use_daemon` daemon). Code that
  calls the hook's internal `_run_hook` without a config now gets a settings
  error raised from it on either route; the cold route used to log it and
  return nothing.
- An unstorable cache miss is now counted only for a call that counted the
  miss itself (#1474, issue #1473). Whether a call had counted a miss was
  decided again when it completed, from the tool's cache eligibility at that
  moment. Eligibility can change while a call is in flight, because tool
  annotations are refreshed by a reconnect or a `tools/list_changed`
  notification. A call that skipped the lookup could then still count an
  unstorable miss, which raised the hit rate over storable lookups in
  `stm_admin` `proxy_stats` above the true rate (the new `mms stats` cache
  block counts this way from its introduction, #1466). The reverse
  flip also dropped the unstorable outcome of a call that had counted its
  miss, when the store was refused before eligibility is checked (a mixed,
  non-text, empty or block-metadata response, for example). Both now follow
  the lookup.
- A server shutdown started by SIGTERM, SIGINT or the parent-liveness backstop
  no longer exits 0 when its teardown was cut short. The exit status was
  meant to say whether the close sequence ran to the end, but the completion
  was recorded in a `finally`, so it was recorded on every path. A
  `CancelledError` that escaped a step, skipping every close after it, still
  exited 0 without the "teardown did not run to the end" warning. Completion
  is now recorded only when the sequence reaches its end, and a new lifespan
  in the same process starts with it cleared (#1465, issue #1459). In local
  macOS runs, SIGINT sent immediately after the MCP handshake cut the
  teardown short this way.
  **Behavior change**: such a shutdown now exits 1 and logs the warning. A
  shutdown whose close sequence and leaked-child sweep both finish still
  exits 0, including one where a step failed inside its own error handling.
- A shutdown started by SIGTERM, SIGINT or the parent-liveness backstop, with
  the teardown watchdog armed, now runs its close sequence shielded from
  cancellation of the AnyIO scopes around the lifespan (#1478, issue #1468).
  The MCP SDK runs the lifespan inside the stdio transport's task group, and
  when that group's scope was cancelled during teardown, AnyIO delivered the
  cancellation into `ProxyManager.stop()`: the closes after it were skipped
  and the leaked-child sweep terminated the upstream. 0.7.10 still exited 0
  then; with the previous entry such a shutdown exits 1.
  This happened when SIGINT came right after the handshake: in local macOS
  runs with SIGINT sent as soon as the client wrote
  `notifications/initialized`, 11 of 20 shutdowns were cut short before and
  0 of 20 after. The shield does not block a direct task cancellation, so the
  per-step time limits still cancel their waits; a second signal still takes
  the immediate-exit path, and the watchdog remains the hard deadline. Not
  shielded: a teardown with the watchdog disabled
  (`teardown_watchdog_seconds = 0`), or one no deliberate shutdown started,
  such as a host unmounting an embedded lifespan. A deliberate shutdown whose
  close sequence is still cut short some other way, and whose teardown then
  reaches its normal exit, exits 1 (previous entry); a second signal still exits with
  128 + the signal number.
- `mms doctor`'s `hook registration` row now says what it can miss. It
  recognizes an STM hook from the command text (in exec form, the command and
  its `args`) by a heuristic, the matching described with the row under
  0.7.10. So some hooks are not counted: a wrapper script whose command names
  neither an STM executable nor `hook`, and spellings such as
  `m"m"s hook # note`, `sh -c 'm"m"s hook'` and `python -mmemtomem_stm hook`.
  (Others are counted, for example `m"m"s hook` and `sh -c "mms hook"`.) A
  hook that is not counted does not by itself keep the row from PASS; the
  other handlers decide. The PASS now reads `N recognized, all passing --host
  claude to mms hook`, and the PASS and WARN details that report on commands
  end by saying such hooks can be missed (the WARN for a settings file that
  cannot be used does not). Recognition itself is unchanged: those hooks are
  still missed, and a command that only mentions both words, such as `mms
  version hook`, is still counted and reported as not checked (#1462, issue
  #1457).
  **Behavior change**: the row's detail text changes, in the text output and
  in `checks[].detail` of `mms doctor --json`. Its statuses, the conditions
  for showing it, and doctor's exit code do not.
- The 0.7.10 notes for `mms doctor`'s `hook registration` row now state the
  conditions of its quote-removal match: a line of at most 4,096 characters,
  made only of plain-word characters (ASCII letters and digits, and
  `_./:=+-`), spaces, tabs and quotes, with balanced quotes; never for a
  handler whose `args` is a list (exec form). They
  said only "a line made only of plain words and quotes, up to 4,096
  characters" (#1469).
  **Behavior change**: none external (documentation only).

## [0.7.10] — 2026-11-21

### Upgrade notes

- **Register the Claude Code hook with `--host claude`.** Hook compression
  replaces tool output only under an explicit `--host claude`. With
  compression enabled, a call routed to the Claude adapter without it now
  warns, on stderr and as a `systemMessage`, when compression would have
  attempted it (#1440), and `mms stats` counts its rows as
  `replacement_not_requested` (#1441). `mms doctor`'s new `hook
  registration` row reports where such a registration is (#1449, #1455).
  Add the flag by hand where the hook is registered; the doctor entry below
  says why `mms hook install --apply` is not the fix. Until then the output
  passes through unchanged, as in 0.7.9.
- **`mms doctor` can report WARN on a setup it passed.** It adds a
  `hook_registration` check (in `--json`, `"id": "hook_registration"`) when
  Claude Code's user settings hold an STM-looking PostToolUse handler or
  cannot be read. A handler lacking `--host claude`, one that does not run
  the hook, one it cannot read as plain words, or unreadable settings make
  the check WARN, which can turn an overall PASS into WARN. The exit code is
  unchanged (#1449, #1455).
- **Hook metrics are labeled by host.** `mms hook` rows record
  `builtin:<host>` (for example `builtin:claude`), the host whose adapter
  handled the call, instead of `builtin` in
  the `server` column of `proxy_metrics` and `proxy_metrics_daily`, and in
  the `server` of `mms stats --json` `by_tool` rows, which are grouped by
  server and tool: rows written before the upgrade stay under `builtin`, so
  one tool can show both. A query or script that selects `server =
  'builtin'` no longer matches new hook rows; `source = 'hook' AND (server =
  'builtin' OR server GLOB 'builtin:*')` covers rows from both versions.
  Surfacing events still record `builtin`.
  `mms stats --json` gains `hook_by_host` and `hook_status`. The text
  output prints per-host lines only when the split adds something (more
  than one host, or a host that cannot replace output); how rows from
  before the upgrade are shown is in the #1439, #1441 and #1446 entries
  below. The per-tool table's server column is 14 characters wide instead
  of 12, MCP rows included. Existing `--json` keys keep their meaning (#1439, #1441,
  #1446).
- **The metrics DB changes the first time this version opens it for
  writing**, which the MCP server, `mms tune` or `mms hook` do when they
  record metrics or tune from them; `mms stats` only reads. `proxy_metrics` gains a nullable
  `hook_compression_status` column (#1441), and the DB gains the
  `proxy_metrics_hook_status_daily` table with `AFTER DELETE` triggers on
  `proxy_metrics` and `proxy_metrics_daily` (#1446). An older STM version
  sharing the file keeps writing rows, which read as `not recorded`. The
  reset in `docs/cli.md` now runs in one transaction.
- **The hook exchanges JSON as UTF-8 and writes ASCII.** Its stdout JSON
  for Claude Code, Codex and Cursor is ASCII-only, with non-ASCII text
  written as `\uXXXX` escapes, so a host that parses it reads the same
  values, while a tool that searches the raw stdout for non-ASCII text has
  to decode it first. Its input is read as UTF-8 whatever the locale, and
  input that fails UTF-8 decoding is handled as a malformed payload: the
  tool output passes through and nothing is surfaced (#1447).
- **More values count as secrets.** The classifier shared by `mms
  import`, `mms host sync` and `mms eject` now also catches values such as
  a URL with a password, a JWT, a recognized provider token behind a
  `Bearer ` prefix, a PEM private-key header and a `password=` label, and
  keys named with `COOKIE`, `BEARER` or `DSN`. It reads the `env` values
  `mms import` and `mms host sync` display, which now show such values as `<REDACTED>`
  (`mms import --show-imported` still reveals them), and the `env` and
  `headers` `mms eject` checks before shelling out to `claude mcp
  add-json`, which then refuses without `--allow-argv-secrets`, asking
  only in the interactive TUI, so a script that ejected such an entry needs
  the flag. Command
  arguments and a payload's `url` are not checked (#1436).
- **Some text output reads differently** for scripts that parse it; the
  `--json` output of `mms host sync` and `mms daemon status` is unchanged.
  `mms hook install` and `uninstall` print a `!` line for an STM-looking
  handler they do not manage and reword uninstall's status lines, while
  config files are written exactly as before (#1456); the `mms host sync
  --plan` preview's hint reads ``Nothing for `mms host sync --apply` to
  do.`` (with the same flags) when that run would change nothing (#1448);
  `mms import` prints a `Note:` line on stderr for each host config source it
  did not inspect and names their count in its empty-result line (#1445); `mms
  daemon status` and
  `start` write control and bidirectional-formatting characters from the
  daemon's answers as `\uXXXX`, so a lone surrogate in the handshake `pid`
  no longer ends the command with `UnicodeEncodeError` (#1435). Exit codes
  are otherwise unchanged.

### Added

- `mms doctor` has a `hook registration` row (#1449, issue #1443). It reads the
  PostToolUse handlers in Claude Code's user settings, the file `mms hook install --host
  claude` writes, and reports by location the STM hook commands that lack
  `--host claude`, so hook compression, if enabled, never replaces their
  output, or that do not run the hook at all (`--help`, a usage error, a
  subcommand or another leftover word). It reads only commands made of plain
  words (in exec form, the `args`), and marks anything else as not checked
  instead of guessing how the shell would run it. That covers quotes, `$HOME`
  or `~`, settings other than `MEMTOMEM_STM_*` before the executable, a
  launcher other than `env` or `uv run --directory`, and the `env` launcher on
  Windows. On Windows, shell form is never read, so those commands, install's
  own output included, WARN with advice to check them by hand. It never shows
  command text, and a settings file it cannot use is a WARN naming the reason,
  never the file's contents. It is not gated on compression being enabled, and
  it is WARN-only, so doctor's exit code does not change. The suggested fix is
  a hand edit rather than `mms hook install --apply`: install merges every STM
  handler it recognizes into one, drops most inline `env` settings, and does
  not recognize a `NAME=value mms hook` line. Project, local and managed Claude
  Code settings are not read. Unless the handler's `args` is a list (exec
  form), a line made only of plain-word characters (ASCII letters and digits,
  and `_./:=+-`), spaces, tabs and quotes, up to 4,096 characters and with
  balanced quotes, is also matched on the words left after quote removal, so
  `m"m"s hook` next to `mms hook --host claude` is counted, marked not
  checked, and the row WARNs. A quoted hook in a longer line, in a line whose
  quotes do not balance, or in a line with any other character (a comment, an
  operator, a line continuation, a non-ASCII letter), is found only by a
  search of the raw text, which can miss it and let the row PASS. A plain
  command whose `hook` is only part of a word, such as `mms status --config
  /tmp/hook.json`, is not counted as an STM hook (#1455, issue #1450).
  **Behavior change**: when the settings hold an STM-looking handler or
  cannot be read, `mms doctor` prints the new row and `--json` gains a
  `hook_registration` check, so a setup doctor passed before can now report
  WARN. The exit code is unchanged.
- `scripts/stm_trial.py --status` (#1454; a source-tree utility, not in the
  wheel) prints the holdout
  trial's progress toward its frozen target as one JSON object: copied
  assignments, pre-freeze and rate-excluded rows, and the provisional count of
  analysable assigned eligible memories, with the extractor's coverage:
  finished and unfinished run counts over all runs, a worst-case time since the
  last copy, and, over gaps whose later run ended at or after the freeze,
  the largest uncovered gap between finished runs, the largest worst-case gap
  (none, with a note, when runs overlap), and the distinct retention settings
  recorded by runs that finished
  at or after it, with a note when a gap outlasts the shortest recorded
  `cleanupPeriodDays`. It applies no retention-gap exclusion and draws no stop
  verdict, because the settings an extractor run recorded cannot prove the
  retention the daemon pruned with. It reads no outcome and nothing per arm,
  opens both databases read-only (SQLite may still create its WAL `-wal` and
  `-shm` files) and counts from one snapshot, and refuses (exit 1) before the
  freeze, under another HMAC key, or on a trial database it cannot read or
  whose path cannot be inspected. The extractor, `--freeze` and `--purge`
  behave as before when spelled out; `--stat`, which abbreviated
  `--stats-retention-days`, is now ambiguous with `--status` and refused.

### Fixed
- `mms hook install` and `mms hook uninstall` no longer keep quiet about an
  STM hook they do not recognize, such as
  `MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED=1 mms hook`. Install added its own
  handler beside such a line and said nothing, and uninstall printed
  `Removed` (or `no memtomem-stm hook found`) while it stayed in the config
  and kept running. Both still leave it in place, but now name the location
  of each handler that looks like STM's hook and is not one they manage,
  never its text. They look where install itself looks in the host's
  config file: `PostToolUse` for Claude Code and Codex, `postToolUse` for
  Cursor, and every entry for Kimi (#1456, issue #1453).
  **Behavior change**: when such a handler is present, both commands print a
  `!` line naming its location: in the written file after an `--apply` that
  writes, otherwise in the current file. Uninstall's status line then says it
  covers only the hook it manages (`Removed the memtomem-stm hook install
  manages.`, `not installed (no memtomem-stm hook that uninstall
  manages).`); install's status lines are unchanged. Separately, an uninstall
  that only prunes empty hook containers (an empty matcher group, event list
  or `hooks` section) now says `Removed empty hook entries
  only (no memtomem-stm hook that uninstall manages).` instead of `Removed
  memtomem-stm's PostToolUse hook.` Config files are written exactly as
  before.
- `mms host sync --plan` no longer tells you to run an `--apply` that has
  nothing to do. The text preview always printed ``Run `mms host sync
  --apply` to execute.``, even when that run had nothing to write — every
  entry unchanged, or the only changed entries ones it skips (a changed entry
  without `--force`, an entry that moved to another host), with no sidecar row
  to re-key or clean up; following it printed `Already synchronized. No
  changes.` The closing line is now decided by the
  same test the apply run uses to decide whether it writes anything: added,
  removed, backfilled, re-stamped and re-keyed entries and stale sidecar
  rows (#1448, issue #1402).
  **Behavior change**: when that run would change nothing, the preview's
  closing line reads ``Nothing for `mms host sync --apply` to do.`` (with the same
  flags the old line named). A preview with changes to apply is unchanged,
  and so are `--json` output and exit codes.
- `mms hook` no longer ignores `MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED`
  silently when the hook is registered without `--host claude`. Output
  replacement still runs only for an explicit `--host claude`, because
  auto-detection cannot tell Claude from Codex. A bare `mms hook`, the form the
  `hook_cmd` module docstring used to show, therefore passed every Bash result
  through, and nothing said why. This release adds two signals: `mms stats`
  counts the retained rows of such calls, with compression enabled and
  routed to the Claude adapter, as `replacement_not_requested` (#1441), and,
  on a call
  routed to the Claude adapter (auto-detection's fallback; a payload with a
  non-empty Codex `turn_id` goes to the Codex adapter and gets no warning) that
  compression would have attempted (a Bash result that passes every check made
  before the compressor runs: safe, structured, over `max_chars`, not already
  compressed, and a budget larger than the sentinel and its newline), the hook
  still passes the output through, writes a warning to stderr, and returns it
  as a top-level `systemMessage`, which Claude Code and Codex document as a warning
  shown to the user. The warning is raised before surfacing runs, so a
  surfacing call that outlives the hook deadline does not erase it. It says
  the attempt was not made, and does not claim the output would have shrunk,
  because the refused path skips the compressor and so the retention guard.
  It asks for `--host claude` to be added where the hook is registered rather
  than naming `mms hook install`, which rewrites only the user settings file,
  leaves a registration it does not recognize in place, and keeps only the
  daemon, timeout and query-text settings of an inline `env` wrapper. The
  docstring example and the docs now state the
  `--host claude` requirement (#1440, issue #1437).
  **Behavior change**: a bare `mms hook` with compression enabled prints a
  warning for each such call, and its JSON output gains `systemMessage` on
  those calls, including when surfacing times out. The tool output itself and
  its recorded size are unchanged. Registering with `--host claude` removes the
  warning and turns compression on.
- `mms import` names the host config sources it chose not to read instead of
  reporting them as missing. When STM cannot tell which file Claude Code or
  Codex uses (`CLAUDE_CONFIG_DIR` or `CODEX_HOME` relative, a custom OAuth
  URL, a legacy `.config.json`, an unusable home directory), cannot name the
  Claude Code project entry (a linked worktree, a submodule, a symlinked
  `.git`), or cannot read Claude Code's config or `.mcp.json` as a JSON
  object, the scan skips that source — and with every source of the host
  skipped the command said `No MCP definitions found from --from=<host>. Is
  the host config in place?`, sending the user to look for a file STM had not
  looked at. Each skipped source now gets one `Note: <source> not inspected:
  <reason>.` line on stderr, ahead of the skipped-entry notes and the result,
  with the reason wording `mms host scan` uses (#1445, issue #1407).
  **Behavior change**: those notes are new stderr lines in `--plan` and
  `--apply` alike, and an empty result with a skipped source now reads `No MCP
  definitions found from --from=<host>; <n> sources were not inspected.` (`1
  source was` for one). Output with no skipped source is unchanged, and exit
  codes are unchanged.
- `mms daemon status` and `mms daemon start` escape for display the values
  they print from a daemon that answers. On `start`'s "daemon already
  running" and "daemon started" lines (which `restart` prints too) those are
  the `pid` and `port`; on `status`'s `running`, `queue:` and `surface
  latency:` lines, every value taken from the daemon's handshake or its ping
  reply. Nothing checks the type of the `pid`, `ltm`, the counters or the
  suggested timeout, so a string `pid` in the handshake or a string counter
  in the reply reached the terminal as it was, control and
  bidirectional-formatting characters included, and a lone surrogate in the
  handshake `pid` (a file in the operator's own `data_dir`) ended the command
  with `UnicodeEncodeError` where the output stream encodes strictly. Each of
  those lines is now escaped as a whole, so a field added to one later is
  covered too (#1435, issue #1431).
  **Behavior change**: on those lines such a character is written as
  `\uXXXX`. A value without one prints as before, and `--json` output is
  unchanged.
- The secret classifier that `mms import`, `mms host sync` and `mms eject`
  share now recognizes credentials under neutral key names. A value that
  parses as a URL with a password (`DATABASE_URL=postgresql://user:pw@host/db`,
  `REDIS_URL=redis://:pw@host`), or that carries a credential the proxy's
  privacy scanner recognizes (a JWT, a provider token behind a `Bearer `
  prefix, a PEM private-key header, a `password=` label), was classified
  non-secret and printed as it was. The key patterns also gain `COOKIE`,
  `BEARER` and `DSN`. A URL with a user and no password (`git@…`) is still
  non-secret, and a URL inside a longer value (`--db=postgresql://…`) is
  not parsed as one (#1436, issue #1345).
  **Behavior change**: such values are now shown as `<REDACTED>` in the
  human-readable output of `mms import` and `mms host sync`, in both `--plan`
  and `--apply` (`mms import --show-imported` still reveals them, in either
  mode), and `mms eject` of an entry written back through `claude mcp
  add-json` (Claude Code user or project scope) now refuses such a payload
  without `--allow-argv-secrets`, or asks on a TTY. A value that only names a
  password label, such as `--password=false`, counts as a secret too.
- `mms stats` splits the `hook` compression ratio by host. `mms hook`
  records every host's native tool calls under one source, and only Claude
  Code's hook can replace tool output; rows from Codex, Cursor and Kimi can
  never shrink, so on a machine with more than one host registered they
  diluted the single `hook` ratio toward zero and nothing on the row said
  which host wrote it. The hook now records the host, and `mms stats` prints
  one line per host under the `hook` line: a host that can replace output
  with its own ratio, one that cannot as `measured only`, and rows with no
  host as `(host not recorded)`. `--json` carries the same split as
  `hook_by_host`. The split also holds under `--all-time`, for rows recorded
  from this version on; earlier rows carry no host and cannot be attributed.
  Why a host's own ratio is low is recorded too; see the next entry (#1439, issue #1438).
  **Behavior change**: `mms hook` writes `builtin:<host>` (for example
  `builtin:claude`) instead of `builtin` in the `server` column of
  `proxy_metrics` and, as rows are trimmed, of `proxy_metrics_daily`. The
  per-tool table of `mms stats` and the `by_tool` rows of its `--json` output
  therefore show one row per host and tool, and the table's server column is
  14 characters wide instead of 12. The `server` recorded with surfacing
  events is still `builtin`.
- `mms stats` says why retained `hook` rows were or were not compressed.
  The hook decided it on every call (output under the threshold, a result
  the retention floor would have cut too far, a failed command, a host that
  cannot replace output) and kept only the size, so a low ratio could not be
  told apart from a broken registration. Each `hook` row now records that
  decision, and under each host that can replace output `mms stats` prints a
  `status:` line counting its rows by it; `--json` carries the counts as
  `hook_status`. With hook compression enabled, a Claude Code hook registered
  without `--host claude`, which never replaces output (#1437), now shows as
  `replacement_not_requested` instead of being folded in with hosts that
  cannot replace output (with compression off it shows as `disabled`). Rows
  written before this version count as `not recorded`; under `--all-time`
  the counts also cover trimmed rows, see the next entry (#1441, issue #1438).
  **Behavior change**: `proxy_metrics` gains a nullable
  `hook_compression_status` column, added the first time this version opens
  the metrics DB for writing (the MCP server, `mms tune` or `mms hook`; `mms
  stats` only reads). An older STM version sharing the file keeps writing
  rows without it (they read as `not recorded`), and each time the two
  versions open the file in turn the schema check runs again: a median of
  about 0.2 ms more per open, measured on one 10,451-row DB that already had
  the column and no concurrent writer, before the next entry's rollup. The `mms
  stats` text output gains the `status:` lines; existing `--json` keys are
  unchanged.
- `mms stats --all-time` counts the hook statuses of trimmed rows too.
  Trimming folds rows into a daily rollup keyed by day, source, server and
  tool, with no status, so counts over the retained rows alone would leave
  out calls that still weigh on the host's all-time ratio; on a machine with
  two hosts registered the retained hook window was under a day. The status of
  each trimmed `hook` row is now kept in a second never-pruned table,
  `proxy_metrics_hook_status_daily`, fed by its own
  database trigger, so rows trimmed by an older STM version sharing the file
  are counted too. Hook calls already in the daily rollup when this version
  first opens the DB were trimmed with no status kept: they are counted once,
  at that point, and the line ends with `status not kept N`. `--json`
  `hook_status` reports `"scope": "all_time"` and a per-host
  `status_not_kept_calls` (`null` under the `retained` scope) (#1446, issue #1442).
  **Behavior change**: the metrics DB gains the table, a second `AFTER
  DELETE` trigger on `proxy_metrics` and one on `proxy_metrics_daily` (a
  deleted daily bucket takes its status rows with it, so the documented
  two-table reset still clears everything), created the first time this
  version opens the DB for writing. Measured against the schema of the
  previous entry: each trimmed hook row costs one more insert, deleting 10,000
  hook rows at once took a median of 61–63 ms instead of 47–49 ms, while the
  mean write at the cap, trims included,
  stayed within run-to-run spread (58–65 µs on both), measured on one
  machine. The schema check that runs each time two versions open the file
  in turn rose from a median of
  0.68–0.78 ms to 0.86–0.96 ms on a 10,000-row DB. `docs/cli.md` now runs the
  reset in one transaction. Under
  `--all-time` the `status:` line says `(retained rows)` only when the status
  rollup is unavailable (not installed yet, or its table or a trigger is
  missing).
- `mms hook` no longer drops the JSON it writes for Claude Code, Codex and
  Cursor when its stdout is not UTF-8 but another ASCII-compatible encoding,
  such as cp1252 on a Windows pipe. That JSON held non-ASCII text as it was: the
  `⟦stm-compressed⟧` marker that starts every compressed Bash output, `…`,
  or Korean in surfaced memories. Writing it failed, the hook logged `hook
  output was not encodable` and printed nothing, so the tool output was never
  compressed and the surfaced memories in the same reply were lost. The hook
  also decoded its stdin in that encoding, which turned non-ASCII tool output
  into mojibake; it now decodes the payload as UTF-8, the encoding JSON is
  exchanged in, and treats bytes that are not UTF-8 as a malformed payload,
  passing the tool output through (#1447, issue #1444).
  **Behavior change**: the hook's stdout JSON for Claude Code, Codex and
  Cursor is ASCII-only, with non-ASCII text written as `\uXXXX` escapes (two
  for a character outside the Basic Multilingual Plane); a host that parses
  it reads the same values as before. Hook input is read as UTF-8
  whatever the locale, with a leading byte-order mark ignored.

## [0.7.9] — 2026-11-15

### Upgrade notes

- **Stop the daemon an earlier build started.** The daemon's config
  fingerprint is now keyed (#1416), so a daemon still running from an
  earlier build is under another fingerprint: `mms daemon stop` and
  `restart` no longer reach it, and hooks start a new daemon beside it. On
  macOS and Linux `mms daemon stop --all` stops it; on Windows, end the
  listed process. One with `daemon.idle_timeout_seconds = 0` never exits on
  its own. Afterwards the old `stm-daemon-*.json` and `.lock` files can be
  deleted, as the entry below describes (keep `stm-discovery.key`: deleting
  or replacing it while daemons run turns them into foreign ones the same
  way). On a `data_dir` it cannot walk and with no key, `mms daemon status
  --json` reports `"state": "unknown"` where it reported `"stale"`.
- **The response cache and the tool-graph consult cache start empty** once.
  Restart running proxies after upgrading: a process from the previous
  release can still write unkeyed rows. Each cache now has a key file
  beside it; deleting or replacing it empties that cache, and an unreadable
  one disables it for the run, as the entry below describes. (#1418, issue
  #1416)
- **The new key files need a filesystem with hard links.**
  `<data_dir>/stm-discovery.key`, the `.key` file beside each cache database
  and `~/.mms/import_state.toml.key` are created with a hard link. Where that
  directory's filesystem has none (FAT, exFAT, some network mounts), the
  daemon cannot be used, that cache runs disabled, and `mms host sync
  --apply` / `mms import --apply` exit 1 before writing. Move the directory
  to a filesystem that supports hard links. (#1416, #1418,
  GHSA-8xcm-66jc-qmfr)
- **`mms host` drift hashes are keyed.** `baseline_hash` and `current_hash`
  become `hmac-sha256:<16 hex>`. Until the first `--apply` that writes
  creates the key, `current_hash` is `null` and so is the `baseline_hash` of
  an earlier version's row; such rows keep their state and are re-keyed in
  place by that write. A lost, replaced or unreadable key changes what is
  reported, as the Security entry below describes. That write moves
  `~/.mms/import_state.toml` to `schema_version = 2`, which 0.7.8 refuses to
  read; to go back, delete the file and run `mms host sync --apply` there.
  A row that pairs an unkeyed `sha256:` hash with a `drift_hash_version`
  other than 1, which 0.7.8 loaded and no release wrote, is now refused on
  load; the same delete-and-sync recovers. Rotate a credential whose entry
  appeared in a report that left the machine. (GHSA-8xcm-66jc-qmfr)
- **Surfacing query digests are keyed, and the selection log drops two
  digests.** New digests start with `hmac-sha256:` and do not compare with
  earlier `sha256:` rows; selection-log records are `schema_version` 2,
  which an older STM's replay and `mms selection feedback` skip. (#1381)
- **With the embedding scorer, a pass whose query or response matches a
  credential pattern is ranked by BM25** instead of being sent to the
  endpoint. `relevance_scorer.privacy_scan_enabled = false` turns the screen
  off. (#1382)
- **Log messages escape control characters.** A tab, a line break, another
  control character, a line or paragraph separator, a bidirectional control
  or a lone surrogate is written as `\uXXXX`, so every message is one line;
  a traceback keeps its lines (#1425, #1422). The text output of
  `mms daemon status` and `stop --all` escapes a fingerprint and a recorded
  `pid` the same way (#1429).
- **`mms daemon status` and `stop --all` list a daemon that holds its lock
  without a handshake** (`pid=?`, `handshake_absent: true`). `stop --all`
  waits for it and exits 1 if its lock is still held, or could not be
  checked, when the wait ends. (#1421)
- **Host discovery reads home variables the way the host does.**
  `CODEX_HOME=""` means `~/.codex`; a relative `CODEX_HOME`, or one with a
  `.` or `..` component, skips Codex discovery. `mms hook install` and
  `uninstall` exit with an error for a relative or dotted
  `CLAUDE_CONFIG_DIR`, `KIMI_CODE_HOME` or `CODEX_HOME`, and for an empty
  `CLAUDE_CONFIG_DIR` or `KIMI_CODE_HOME`. (#1404, issue #1345)
- **An entry whose baseline source was skipped reads `not_inspected`** where
  a same-name entry at another host made it `unchanged` or `changed`.
  (#1403, #1414)
- **A `<python> -m` host entry for STM or LTM counts as STM's own
  registration or the LTM companion**: `mms init`, `mms add --from-clients`,
  `mms import` and `mms host sync` no longer offer it, `mms eject` refuses
  it, and one already imported shows as `removed_at_host`. (#1383, #1400)
- **An upstream prefix ending in a newline is refused** by `mms add
  --prefix`, and an imported host entry whose name ends in one gets prefix
  `mcp`. Saved prefixes are not migrated. (#1391)
- **TRUNCATE's code-aware previews change shape**: every remaining block's
  signature line first, then body lines while the budget lasts. (#1410)
- **`stm_compression_feedback` stores a placeholder for a `missing` text the
  privacy screen flags**, and its reply says so. (#1380)
- **On macOS with Python 3.12**, the leaked-child sweep after a failed LTM
  adapter shutdown sends SIGKILL to a child that outlives its SIGTERM,
  where it stopped with `AttributeError`. (#1384)
- **Hint text only:** `mms project enable` (#1390), `mms host sync` (#1399),
  `mms import --plan --allow-project-configs` (#1401) and the `mms host
  status` missing-baseline footer (GHSA-8xcm-66jc-qmfr) now name a command
  that works. Exit codes and what is written are unchanged.

### Fixed

- A value named in a log message can no longer split or reorder the line. The
  log formatter escaped an attached traceback only and left each message's
  values to its call site, and most call sites wrote them as they were.
  Config does not restrict the characters of an upstream server key or its
  `prefix`, and many of the proxy's log lines name one of the two, so a key
  with a newline in it — in a hand-edited or imported `stm_proxy.json` — made
  a line such as `Connected to '<key>' (3 tools discovered)` continue on a
  second line that read as a record of its own, and a bidirectional control
  or an escape sequence in it reached the terminal and the log file as
  itself. The formatter every STM handler uses (stderr, the log file, the
  daemon's log, `mms hook`'s stderr) now escapes the whole rendered line,
  the way the CLI escapes the same values (#1425). That covers the cache path
  quoted by the warning "Tool-graph consult cache could not be opened at",
  which a newline in the consult cache path split across two lines (#1422).
  **Behavior change**: in a log message, a tab, a line break, another control
  character, a line or paragraph separator, a bidirectional control or a lone
  surrogate is written as `\uXXXX`, wherever in the message it is. Every
  message is therefore one line; a message that carried a line break,
  including one logged by a library STM uses, is written on one line with
  `\u000A` where the break was. A message with none of those characters is
  unchanged, and a traceback keeps its lines.

- `mms daemon status` and `mms daemon stop --all` escape for display two
  values they read from files in `data_dir` and used to print as they were.
  One is the fingerprint of a daemon under another config, which is taken
  from its handshake's file name (`stm-daemon-<fingerprint>.json`): a name
  carrying a control or bidirectional-formatting character reached the
  terminal with it, and one that was not valid UTF-8 (Linux allows such a
  name) was written out as the bytes it was or, where the output stream
  encodes strictly, ended the command with `UnicodeEncodeError` at the first
  line naming it. The daemons listed from a `.lock` file name (see the next
  entry) are escaped the same way. The other value, in `status` only, is the
  `pid` recorded in this config's handshake when no daemon answers for it,
  which was printed whatever JSON value the file held. Both now appear with
  such characters as `\uXXXX`; a name or pid without any is printed as
  before. `--json` was not affected — JSON encoding already escaped them —
  and still carries both values as found. The file has to be in the
  operator's own `data_dir` (#1429).
  **Behavior change**: in the text output of `mms daemon status` and
  `mms daemon stop --all`, such a character in a fingerprint or `pid` is
  written as `\uXXXX`, and a file name that is not valid UTF-8 no longer ends
  the command with `UnicodeEncodeError`. `--json` output is unchanged.
- `mms daemon status` and `mms daemon stop --all` find a daemon under another
  config fingerprint that holds its lifetime lock without a handshake. A
  daemon holds the lock from before it publishes its handshake until after
  its teardown has removed it, and daemons under other fingerprints were
  found through handshakes only, so for those two stretches one was not
  listed: `status` reported `stopped` with an empty `foreign` list and
  `stop --all` reported nothing to stop, both with exit 0. Such a
  daemon is now found by its lock file and listed as `pid=?` with `no
  handshake; lock held — starting or shutting down`; in `status --json` its
  `foreign` entry has `handshake_absent: true`, `listening: false` and
  `"lock": "held"`. `stop --all` waits for its lock to be released and never
  signals it, as for any listed daemon that is not accepting. Lock files left
  by daemons that have exited are not listed: only a lock that is held, or
  that could not be checked, is. For a lock file with no handshake, "held"
  is judged over up to three further rounds, each after a 20 ms pause,
  because testing a lock takes it for an instant and two commands
  looking at the same file would otherwise report each other; a lock file on
  a filesystem without file-lock support is listed as one that could not be
  checked rather than as held. The state reported for this config is
  unchanged (#1421).
  Looking at another fingerprint's lock no longer creates anything. `status`
  and `stop --all` used to create the lock file of a fingerprint whose
  handshake was stale and whose lock file was gone, and to create the target
  of a lock file that was a dangling link and then read that lock as free;
  they now open only a lock file that already exists.
  **Behavior change**: `mms daemon status` lists such a daemon under
  `foreign` where it listed none. `mms daemon stop --all` waits for its lock
  and exits 1 if the lock is still held, or could not be checked, when the
  wait ends, where it exited 0 with nothing to stop.

- The response cache's row keys and the tool-graph consult cache's backend
  fingerprint are keyed. A response-cache key was a plain SHA-256 of the
  server, tool, call arguments and context query, and the consult cache's
  `provider_fingerprint` a plain SHA-256 of the backend's command and
  arguments, stored in every row. A cached body does not always reveal its
  arguments, so anyone holding a copy of either database could confirm a
  guessed call or command line by recomputing the value. Both are now an
  HMAC under a random key kept in a separate file beside the database
  (`proxy_cache.db.key`, `toolgraph_consult.db.key`, mode `0600`, created on
  first open), so the database file alone no longer serves as that check.
  Server and tool names and cached bodies are stored as before and are not
  covered. The one-time purge of old rows is logical: their bytes can remain
  in the file's free pages, so before sharing a copy, stop STM and delete the
  cache database (it is recreated empty), unless another store shares that
  file (#1418, issue #1416).
  **Behavior change**: the response cache and the consult cache start empty
  after the upgrade (response-cache key schema 8, consult scope key 2). A
  deleted or replaced key file empties its cache on the next open; replace
  one only while no STM process has that cache open. An
  unreadable or malformed key file disables that cache for the run, with a
  warning that names the file; moving it aside makes a new one. The key file
  is created with a hard link, so a cache directory on a filesystem without
  hard links (FAT, exFAT, some network mounts) runs without that cache. A
  process from the previous release that keeps running can write unkeyed
  rows after the purge, so restart running proxies after upgrading.

- The daemon's config fingerprint is keyed. It names the handshake and lock
  files under `data_dir` (`stm-daemon-<fingerprint>.json` / `.lock`) and is
  stored in the handshake, and it was a plain SHA-256 over the surfacing
  settings — the LTM command line and `ltm_mcp_headers` included — so anyone
  holding a handshake, or just a directory listing, could confirm a guessed
  header value by recomputing it. It is now an HMAC under a random key in
  `<data_dir>/stm-discovery.key` (mode `0600`), created by the first process
  that needs a daemon to exist: `mms daemon start`, a hook's spawn request,
  the standalone proxy when it starts with `surfacing.use_daemon` on, or the
  daemon itself. `mms daemon status` and `mms daemon stop` never create it or
  change its mode (#1420); with no key they report `stopped` /
  `no running daemon` for this config, and on a `data_dir` with no daemon
  files they create nothing. The same settings still feed the fingerprint,
  so a rotated header still gets a new
  daemon. An existing key that cannot be read or parsed is an error, not a
  fallback to an unkeyed value: `mms daemon start`, `stop` and `status` exit 1
  with one line naming the file (`status --json` reports
  `"state": "unknown"` with an `error` field, and still lists the daemons
  published under `data_dir`), `mms daemon stop --all` first acts on those
  daemons as it does on any under a different config (signalling them on
  macOS and Linux; on Windows, end the processes), the hook takes its
  configured fallback, standalone surfacing logs one warning and reports the
  daemon as unavailable until STM restarts (from the moment it reads the
  key: at startup, or at its next spawn request if the key is damaged later
  — requests to a daemon it already found go on), and
  `mms health` / `mms doctor` report it as an unreachable daemon with their
  usual exit codes. Moving the file aside makes a new one (#1416). `status`
  and `stop` read the key once per run, so a key removed while one runs does
  not make `status` list this config's daemon under `foreign` as well,
  `stop --all` signal it as a foreign one, or `stop` fall back to signalling
  it by pid; the run finishes
  against the fingerprint it started with (#1423).
  **Behavior change**: every daemon started by an earlier build is under a
  different fingerprint after the upgrade, as after a protocol change:
  `mms daemon status` lists it as running under a different config,
  `mms daemon stop` and `restart` do not reach it, and `mms daemon stop --all`
  does (on Windows, end the process). One with an idle timeout exits on its
  own; one with `daemon.idle_timeout_seconds = 0` has to be stopped that way.
  The earlier build's `stm-daemon-*.lock` files are not removed and still
  carry the old, recomputable fingerprint in their names: after
  `mms daemon stop --all`, with no STM process running under any environment
  that uses this `data_dir`, every `stm-daemon-*.json` and `stm-daemon-*.lock`
  there can be deleted (they are recreated on demand; keep
  `stm-discovery.key`). Deleting or replacing the key while daemons run
  leaves them under a fingerprint nothing derives any more — `status` lists
  them as foreign, `stop --all` signals them (on Windows, end the processes),
  and a standalone proxy that was
  already running keeps looking for the old one until it restarts. The key is
  created with a hard link, so on a `data_dir` whose filesystem has none the
  daemon cannot be used. `mms daemon status` on a `data_dir` it cannot walk
  (a dangling symlink above it) with no key now reports `"state": "unknown"`
  with an `error` field instead of `"stale"` with `handshake_unreadable`.

- The surfacing query digest is keyed, and the selection log stops writing
  argument digests. The query digest — written to `surfacing_events.query`
  when `persist_query_text` is off (always, on the hook daemon path), to
  `surfacing_opportunities.query_digest`, and to the surface webhook's
  `query` — was a plain `sha256` of the query, so anyone holding a stored or
  delivered value could confirm a short or guessable query by hashing
  candidates. It is now an HMAC under the feedback DB's key, written as
  `hmac-sha256:<16-hex>`; the proxy and the daemon share that DB, so they
  agree on a query's digest. The key is stored in that same DB file, so this
  protects copies that travel without it — `surfacing_stats` output, a
  webhook payload, an exported row — not someone who has the file. No
  shipped entry point wires a webhook; an embedder that passes a
  `webhook_manager` gets the keyed form only under `persist_query_text =
  false`, and by default still receives a non-sensitive query verbatim.
  Without a feedback DB (the one-shot
  hook path) the key is random per engine and nothing is persisted. The
  selection log stops writing `args_sha256` and
  `candidate_features.query_sha256`, unkeyed digests of the call arguments
  and of the ranking query taken from them; no reader used either. Its
  records are now `schema_version` 2, and every reader accepts 1 and 2
  (#1381).
  **Behavior change**: new query digests start with `hmac-sha256:` and are
  not comparable with the `sha256:` values of rows written earlier, which are
  left as they are and still render as digests in `surfacing_stats`.
  Selection-log records lose two fields and carry `schema_version: 2`; an
  older STM's replay and `mms selection feedback` skip them as unsupported,
  while its `selection_stats` still counts them.

- The embedding relevance scorer (`relevance_scorer.scorer = "embedding"`) no
  longer sends credential-bearing text to its endpoint. It sends the context
  query and each section's title and first 500 body characters, and nothing
  screened them, while the LLM compressor's credential scan (#289) kept the
  same responses away from a hosted summarizer. A pass now goes to BM25
  instead when the query, a section as sent, a whole section, or the response
  the sections came from matches a credential pattern. The response counts
  because SELECTIVE and SCHEMA_PRUNING score a JSON key and its value as
  separate pieces, which a per-section check cannot see as one pair; it is
  read with JSON string escapes decoded, so `\u0070assword` counts. The new
  `relevance_scorer.privacy_scan_enabled` (default `true`) turns the screen
  off, and with it off for a non-loopback `embedding_base_url` the proxy logs
  a WARNING at startup and again when a config edit rebuilds the scorer
  (#1382).
  **Behavior change**: with the embedding scorer configured, a call whose
  response or query matches a credential pattern is ranked by BM25 for that
  pass. It is not counted as a `scorer_fallback`.

- `mms host status` and `mms host sync` no longer judge a registry entry by
  another host, or re-stamp its baseline from one, while the host config that
  baseline came from was skipped. Before, a same-name entry at another host
  made the entry `unchanged` or `changed` against that host, although the
  baseline's own host had not been read. The same rule now also comes before
  the hash-version check, so a baseline this release cannot compare (one
  whose drift-hash key was lost, see the Security entry) is not re-stamped
  from another host's entry and given that host as its source (#1403, #1414).
  **Behavior change**: those entries now read `not_inspected`, with the
  skipped source's reason, where they read `unchanged` or `changed`. In
  `mms host sync --json` they are listed under `not_inspected` instead of
  `skipped_changed`, or instead of being counted in `summary.unchanged`.
  `mms host sync --apply` (with or without `--force`) keeps their recorded
  host shape and source; it can still re-key an earlier version's hash in
  place. In `mms host status --json` their `current_hash` is the other
  host's entry's hash when there is one and a drift-hash key exists, and
  `null` otherwise.
- TRUNCATE's code-aware output names more of the blocks it cannot keep whole.
  Those blocks are previewed after a `... (N more blocks)` line, and the
  previews used to be built one block at a time, each with its body lines, so
  on a tight budget the first few blocks used it up and the rest were dropped
  or shown as `# <signature>` — for SQL only the keyword, `# WITH` or
  `# SELECT`. Now every block's signature line goes in first, and body lines
  are added one round at a time while the budget lasts. On the bench's
  `code-python-etl` task at its 800-character budget this names all 7
  remaining blocks instead of 4. Since 0.6.6 a block no longer opens with the
  blank lines before it, so they stopped filling its preview window, previews
  grew a body line, and fewer blocks fit.
  **Behavior change**: a preview is the block's first non-blank line plus up
  to three more non-blank lines, in place of the non-blank lines among the
  block's first four physical lines, and keeps its indentation. A signature
  line is placed cut to 80 characters with `…` and, when the budget allows,
  gets its whole line back before any block gets a body line; a
  block is shown as `# <signature>` only when not even its cut signature
  fits. Blocks are named in order, so a long block early can take the room a
  later short block used to get, and a signature still cut at 80 characters
  hides whatever comes after that point, a name included (#1410).
- On macOS with Python 3.12, the leaked-child sweep that runs when an LTM
  adapter's shutdown fails no longer stops with `AttributeError: module 'os'
  has no attribute 'waitid'` right after its SIGTERM, before it could send
  SIGKILL to a child that ignored the SIGTERM. CPython has
  `os.waitid` on macOS only from 3.13; without it the sweep now asks
  `os.getpgid`, which the macOS kernel answers with "no such process" for an
  exited child nobody reaped yet, so the sweep still does not wait out its
  escalation window for a child that already died (#1384).
  **Behavior change**: on macOS with Python 3.12, that sweep now runs to
  the end: a child still alive when its escalation window closes is sent
  SIGKILL, where the sweep ended with the `AttributeError`. Other platforms
  and Python versions are unchanged.
- An empty or relative host home variable no longer points STM at files in the
  current directory. Before, `CODEX_HOME=""` made `mms import` and
  `mms host sync` read `./config.toml` as the Codex user config, outside
  `--allow-project-configs`, and let a trust entry in that same file admit
  `./.codex/config.toml`; a relative `CLAUDE_CONFIG_DIR`, `CODEX_HOME` or
  `KIMI_CODE_HOME` made `mms hook install` and `mms hook uninstall` read and
  write a file under the current directory. Each value is now read the way the
  host reads it, measured on Codex CLI 0.167.2 and Kimi Code 0.39.0: Codex
  treats an empty `CODEX_HOME` as unset, while Claude Code and Kimi Code
  resolve an empty or relative value against their own working directory,
  which STM does not know (#1404, issue #1345).
  **Behavior change**: `CODEX_HOME=""` now means `~/.codex`. A `CODEX_HOME`
  that is relative or contains a `.` or `..` component makes Codex discovery
  skip both Codex configs: `mms import` imports nothing from Codex, and
  `mms host status` and `mms host sync` show entries imported from them as
  `not_inspected` instead of removing them. `mms hook install` and
  `mms hook uninstall` exit with an error naming the variable when
  `CLAUDE_CONFIG_DIR` or `KIMI_CODE_HOME` is empty, relative or contains `.`
  or `..`, and when `CODEX_HOME` is relative or contains `.` or `..`. A value
  starting with a literal `~` counts as relative. Before, the hook commands
  expanded a literal `~` and fell back to the default file for an empty
  value.
- A new upstream prefix can no longer end in a newline. The prefix rule is now
  checked against the whole value: before, `"fs\n"` passed (`$` also matches
  just before a final newline) while `"fs\n\n"` was refused. This applies to
  the prefix given to `mms add` or typed at the `mms add --from-clients` and
  `mms init` prompts, and to the prefix that `mms import` and `mms host sync`
  derive from a host config entry's name: a name ending in a newline now gets
  the fallback prefix `mcp` instead of keeping the newline (#1391).
  **Behavior change**: `mms add --prefix` with a trailing newline now exits
  with the invalid-prefix error, and an imported or synced host entry whose
  name ends in a newline is registered with prefix `mcp`. Prefixes already
  saved in the proxy config or `~/.mms/registry.toml` are not migrated on
  upgrade or load; `mms host sync --apply --force` can still replace such a
  registry entry with the newly derived one when its host shape changed.
- `mms project enable` with a name that is not in the registry (when the
  registry has other entries) now suggests `mms import --apply`, which adds
  MCP definitions from host configs to `~/.mms/registry.toml`. It used to
  point to `mms list`, which lists the proxy config's upstreams, not the
  registry names the command checks against. The error still lists the
  registered names. With an empty registry, the command now suggests
  `mms import --apply` instead of `mms import --from <host>`: without
  `--apply`, `mms import` only previews and writes nothing, so re-running
  `mms project enable` as the message said failed again (#1390).
  **Behavior change**: only the hint text of these two errors changes; the
  exit code and the name check are the same.
- `mms host sync` now points at a command that actually re-stamps a changed
  entry (#1399). The footer for entries whose shape changed at the host said
  `Use mms host sync --force to acknowledge.`, but `sync` defaults to
  `--plan`, so `--force` alone only previews. That preview then ended with
  `Run mms host sync --apply to execute.`, which drops `--force`, and the
  `--apply` run printed the same `--force` footer and `Already synchronized.
  No changes.` Following the hints went round in a loop without writing
  anything. The footer now says `Use mms host sync --apply --force to adopt
  the host shape.`, the plan's closing line keeps `--force` when the preview
  had it, and both carry `--yes` and `--allow-project-configs` when the run
  was given them. Neither of those two is added when the run was not given
  it: the copied command still asks for confirmation (and, without a
  terminal, stops until `--yes` is added), and an entry from a project-local
  config still needs `--allow-project-configs`; both refusals name the flag.
  The `sync` help and `--force` option help now say `--force` takes effect
  only with `--apply`.
  **Behavior change**: only the text output of `mms host sync` changes; exit
  codes, the `--json` payload, and what is written are the same.
- `mms import --plan --allow-project-configs` now ends with an apply hint that
  keeps the flag (#1401). It printed `To apply: mms import --from <host>
  --apply`, and running that refused the project-local entries the plan had
  just listed; with the flag given, the plan also leaves out its note that
  `--apply` needs it, so nothing said the hint was incomplete. The flag is
  still not added when the plan was not given it: the plan's note and the
  apply refusal name it, the same rule as `mms host sync`'s hints. The
  plan's `--show-imported` hint for redacted secrets follows the same rule, so
  going from it to its own apply hint keeps the flag too.
  **Behavior change**: only those two hint lines change; exit codes and what
  is written are the same.
- A host entry that starts STM or LTM as `<python> -m <module>` is now
  recognized as STM's own registration or the LTM companion, like the
  `mms` / `memtomem-server` forms already were. That is the form STM writes
  for its own registrations (`-P -m memtomem_stm`) and the one LTM's
  `mm init` writes (`-m memtomem.server`); only the console-script names
  were matched, so such an entry under a name other than the defaults was
  offered as an upstream, which made STM proxy itself or register LTM
  twice. Only the modules that start those two servers count, and only when
  the command is a Python interpreter whose own `-m` selects one, read with
  Python's option rules: the bundled `memtomem_stm.demo_server` upstream is
  still imported, and a `-m` given to a script or another program is not
  read. A wrapper that starts Python itself (`uv run python -m …`) is not
  recognized by its module. (#1383, #1400)
  **Behavior change**: `mms init`, `mms add --from-clients`, `mms import`
  and `mms host sync` no longer offer such entries, the plugin and Codex
  registration reports leave them out, and `mms eject` refuses them as
  STM's own registration. An entry of this form already imported into
  `~/.mms/registry.toml` now shows as `removed_at_host` in
  `mms host status`.
- `stm_compression_feedback` no longer stores a `missing` text the privacy
  screen flags. The text describes what a compressed response dropped, so it
  often quotes the dropped line, and it was written to
  `compression_feedback.missing` as given, while writers such as the response
  cache and the selection log screen first. It is now checked the way the
  response cache checks a response
  (credentials and PII, including after decoding JSON string escapes, and
  text that is still escaped after the last decoding pass); such a text is
  stored as `[not stored: withheld by the privacy screen]`. The report is
  still recorded with its server, tool, kind and trace id: the tuner counts
  reports by server, tool and kind, and nothing reads the text back. (#1380)
  **Behavior change**: for such a text the stored value is the placeholder,
  and the tool's reply adds `the description was withheld by the privacy
  screen and not stored`. Rows written before this change are not rewritten.

- The "missing baseline hash" footer of `mms host status` names
  `mms host sync --apply` where it named `mms import --apply`. `mms import
  --apply` stamps only an entry with no sidecar row; for a row that exists
  but cannot be compared it answered "Already up to date" and the entry
  stayed `no_baseline`. On this release such a row is one whose drift-hash
  key was lost (see the Security entry); an unkeyed row with a hash version
  other than 1, which no release wrote, is now refused on load instead.
  `mms host sync --apply` stamps an entry with no row and one whose row
  cannot be compared, for any entry a host scan still finds, except one
  whose baseline source the scan skipped, which stays `not_inspected`
  (GHSA-8xcm-66jc-qmfr).
  **Behavior change**: only the footer text changes.

### Security

- `mms host status --json` and `mms host sync --json` no longer print a hash
  that confirms a guessed credential. The drift hash covers a server's
  `command`, `args` and `env` values. It was the first 16 hex characters of a
  plain SHA-256 of them, printed as `baseline_hash` / `current_hash` and
  stored in `~/.mms/import_state.toml`, so someone who saw a report and knew
  the rest of the entry could confirm a guessed `env` value by recomputing
  it. The hash is now an HMAC under a random key kept in
  `~/.mms/import_state.toml.key` (mode `0600`, created by the first
  `mms import --apply` or `mms host sync --apply` that writes), and no
  unkeyed value is printed. A report made by an earlier version still
  confirms guesses: rotate a credential whose entry appeared in one that left
  the machine. The key sits beside `registry.toml`, which holds the same
  values in plain text, so this covers reports and copies of the sidecar, not
  a copy of the whole directory. (GHSA-8xcm-66jc-qmfr)
  **Behavior change**: `baseline_hash` and `current_hash` are now
  `hmac-sha256:<16 hex>`, differ between installations, and cannot be
  recomputed from a host config. While no key file exists — after upgrading,
  until the first `--apply` that writes — `current_hash` is `null`, and so is
  the `baseline_hash` of a row an earlier version wrote. `state` does not
  depend on either field. A sidecar row that pairs an unkeyed `sha256:` hash
  with a `drift_hash_version` other than 1 is now refused on load like any
  other malformed row; no release wrote one. Baselines written by an earlier
  version keep their state: they are compared as before, and
  `mms host sync --apply`, or an `mms import --apply` that finds at least
  one host definition, re-keys them in place (`REKEY` in the plan,
  `summary.rekeyed` in `--json`); until then the sidecar still holds the
  unkeyed values. That write also moves the sidecar to `schema_version = 2`
  with a `drift_key_id` on each row, which an earlier STM refuses to read: to
  go back, delete `~/.mms/import_state.toml` and run `mms host sync --apply`
  there, which stamps every entry from the host's current config.
  If the key file is lost or replaced, the rows it stamped read `no_baseline`
  and `mms host sync --apply` stamps them again from the host's current
  config, so an edit made there in between is not reported. An unreadable or
  malformed key file is an error (exit 1, naming the file) for `mms host
  status`, `mms host sync` and an `--apply` that writes, and is left as it
  is; moving it aside counts as losing it. The key file is created with a
  hard link, so with `~/.mms` on a filesystem without hard links `--apply`
  exits 1 before writing anything.

## [0.7.8] — 2026-11-14

### Upgrade notes

- **Refresh every host registration written by an earlier version, and the
  demo upstream if it is configured.** STM now writes
  `<python> -P -m memtomem_stm`, but an existing registration, and an existing
  `upstream_servers.demo` entry, is kept on upgrade and still starts with the
  project directory on Python's import path. The command for each client, and
  the `args` to set for the demo upstream, are under **Action required** in
  the Security entry below. (GHSA-2p94-5932-5f3p)
- **Stop a running daemon after upgrading.** The daemon protocol stays v9 and
  the package version is not part of a daemon's fingerprint, so hook calls
  keep reaching a daemon the old build started, which runs 0.7.7's code,
  started without `-P`, until it exits (an idle one does after
  `idle_timeout_seconds`, 900 by default). After upgrading, quit the MCP hosts
  that run STM and stop the old daemon as in steps 1–3 of the
  [Upgrading runbook](docs/guides/operations.md#upgrading): on macOS and
  Linux `mms daemon stop --all` reaches a daemon a host started under another
  config fingerprint; on Windows `--all` does not signal one, so stop its
  process from Task Manager. Fix an OTLP endpoint the #1378 note below
  refuses first, since `mms daemon` loads the config. Nothing has to be
  stopped before upgrading.
- **Surfacing skips a call whose query carries a credential or an email
  address.** A query that matches a privacy pattern is no longer searched as
  its digest (#1353). When the query comes from a `query_template` or from
  the arguments, the raw arguments are checked first, so a secret in an
  argument the query would not have used also ends the call (#1357); a query
  the agent supplies for a tool without a template is used as given, and such
  a call still surfaces when that query is clean. A skipped call delivers
  nothing, Pinned Context included, writes no `surfacing_events` row and
  fires no webhook; `surfacing_stats` shows it as `sensitive_query`. There is
  no switch.
- **More text counts as sensitive at every privacy gate:** a credential
  directly against Hangul, kana, Han or an accented Latin letter, and an
  email address with a particle attached. Under the default
  `exposure.profile` `strict`, an upstream tool whose metadata carries such a
  credential is withheld from `tools/list` (`review` demotes it). Two inputs
  that loaded on 0.7.7 are now refused: an OTLP `endpoint` whose host or path
  carries such text fails config validation, also with OTLP disabled, and
  `mms selection replay --dataset` exits 1 on a dataset that carries it
  ("dataset matched sensitive-content patterns"). A JWT whose third segment
  is only hyphens from its eighth character on, directly before a non-ASCII
  word character, no longer matches. (#1378)
- **More Reads surface memories at the default settings.** A native-tool
  query made only of path tokens needs `max(1, min_query_tokens - 1)`
  tokens, 2 at the default, so `tests/test_server_tools.py` and `/etc/hosts`
  now give a query. Raising
  `min_query_tokens` tightens Reads again. (#1350)
- **A shell command that names a bare temp directory** (`/tmp`,
  `/private/tmp`, `/var/folders`, `/private/var/folders`) gives a shorter
  hook query, or none. (#1343)
- **Under `delivery_format: "structured"`, results are held to the serialized
  budget on more paths.** SELECTIVE and HYBRID return a table, progressive
  delivery or `budget_exceeded` where they returned an over-budget success
  (#1354, #1376); their store-error degrade returns a shorter truncation or
  `budget_exceeded` (#1367); the PROGRESSIVE store-error degrade returns a
  truncation with no key instead of the full text when that would not fit,
  or `budget_exceeded` when no truncation fits (#1375). Legacy delivery is
  unchanged.
- **The response cache is emptied once on upgrade** (schema v7). (#1376)
- **A legacy hybrid table of contents lists the tail's real headings** when
  the head cut lands inside a code fence or mid-line, so the listed keys
  differ for such a response. (#1354)
- **Selection and progressive keys keep resolving** through a config reload
  or a call on another pending-store backend, where they answered "not found
  or expired"; the in-memory selective store is no longer emptied when a
  `selective` block changes, and progressive responses from tools without a
  SQLite `selective` block are no longer stored on disk. (#1366, #1371)
- **A selection expires by the `pending_ttl_seconds` it was published
  under.** Rows written before the upgrade carry no TTL of their own and
  expire by the configuration that first opened the store; upgrade together
  the instances that share a `pending_store_path`. (#1372)
- **A SELECTIVE/HYBRID call cancelled during shutdown while its compress is
  already running off-thread now writes its selection,** and `stop()` can
  wait for one store operation in progress. A queued job that no worker has
  picked up is released without compressing. (#1373)
- **Stats classify more precisely.** With `use_daemon` on, a busy, an
  unanswering and an expired daemon count as `daemon_busy`, `ltm_unavailable`
  and `error_timeout` instead of `ltm_call_failed` (#1355). `mms stats`
  reports totals on a database whose sums overflow, and prints "Possibly
  incomplete before …" after the rollup markers were erased (#1356).
- **Smaller output changes:** a `query_template` argument that cannot be
  rendered is a `no_query` skip, and a deeply nested argument the template
  does not name no longer stops the call from surfacing (#1377); the
  auto-tuner leaves `min_score` alone on an empty batch (#1374); tool
  profiles are read as one snapshot (#1360).

### Security

- STM now starts its own `python -m` interpreters with `-P`. The surfacing
  daemon, the command that `mms init` and `mms register` write into a host
  registration, and the demo upstream were started as plain `python -m …`,
  which puts the working directory, normally the user's project, first on the
  import path. A `memtomem_stm` package there, or a module that Python or STM
  imports (`types.py`, `click.py`, `mcp/`), ran in STM's place. `-P` stops
  Python from adding that entry; a `PYTHONPATH` entry that names the working
  directory still applies. (GHSA-2p94-5932-5f3p)
  **Behavior change**: the registration STM writes is now
  `<python> -P -m memtomem_stm`, and the demo upstream's `args` are
  `["-P", "-m", "memtomem_stm.demo_server"]`.
  **Action required**: an existing registration is kept on upgrade, so one
  written by an earlier version still starts without `-P`, and STM cannot
  protect such a launch from inside: Python imports from the working directory
  before any STM code runs. Refresh each one,
  passing the same `--config <path>` if the registration uses a non-default
  config (the refresh writes the config path resolved where it runs):
  - project `.mcp.json`: from that project,
    `mms register --client json --replace-registration`. `mms register` now
    prints this command when it keeps such an entry;
  - Claude Code user scope:
    `mms register --client claude --replace-registration`;
  - Codex: `mms register --client codex --replace-registration`;
  - a host config edited or copied by hand: insert `"-P"` before `"-m"` in the
    entry's `args`;
  - the demo upstream: set `upstream_servers.demo.args` in `stm_proxy.json` to
    `["-P", "-m", "memtomem_stm.demo_server"]` (`mms init --demo --resume`
    leaves that entry as it is).
- deps: the lockfile moves `opentelemetry-api` from 1.45.1 to 1.45.2 for
  CVE-2026-126360 (GHSA-mf5v-w3w3-f6cg, quadratic-time `traceparent`
  parsing), with the OpenTelemetry SDK and exporter packages it is released
  with. STM declares no `opentelemetry-api` floor; it arrives through `mcp`
  and the `otlp` and `langfuse` extras, so an environment that pins an older
  version must move it up itself (#1388).

### Fixed

- A per-tool `query_template` no longer raises `RecursionError` out of
  surfacing when a tool argument is nested past the interpreter's recursion
  limit, which varies by platform and Python version (the Windows CI lanes
  failed at 5,000 levels). Every argument used to be stringified, including
  ones the template does not name; now only named arguments are rendered, and
  when `str()` of one raises `RecursionError` the template yields no query, so
  the call is skipped as `no_query` instead of
  being recorded as `error:RecursionError` and raised to the caller. Templates
  that rendered JSON arguments before render the same text. (#1377, #1364)
  **Behavior change**: on 0.7.7 such a call still returned the tool result,
  without memories, and logged "Surfacing failed for …" with a traceback.
  A call whose deeply nested argument the template does not name now
  surfaces on the rendered query; one whose named argument cannot be rendered
  is recorded as the healthy skip `no_query` instead of
  `error:RecursionError`.
- Under `delivery_format: "structured"`, SELECTIVE and HYBRID (`tail_mode:
  "toc"`) hold two further passthroughs to the serialized result budget, beyond
  the within-budget one in the next entry. An
  empty text block whose upstream metadata (result `_meta` or text-block
  annotations) leaves no room in the budget used to succeed over it (599
  serialized characters at a 500-character budget, as reported); it now returns
  `budget_exceeded`, as PROGRESSIVE already did. With
  `token_estimation_mode: "unicode"`, a response within `max_result_tokens` was
  returned intact without the serialized check, so JSON escaping or metadata
  could take it past the budget (675 serialized characters at 500, escaped text
  and no metadata); it is now returned intact only when it fits, and otherwise
  gets a table, progressive delivery or `budget_exceeded` like a longer
  response. Other strategies keep their character budget in structured
  delivery; `docs/compression.md` now says so. (#1376, #1359)
  **Behavior change**: these structured calls return `budget_exceeded` or a
  table where they used to return an over-budget success. The response cache
  schema moves to v7, so the cache is emptied once on upgrade: entries stored
  by older releases could hold such a success, and a cache hit is served
  before any budget check.
- HYBRID (`tail_mode: "toc"`) reads the tail's headings from the whole
  response. The tail slice was parsed on its own, so a head that ended inside
  a code fence turned `# comment` lines in the code into headings and lost
  every real heading after the fence, and a head that ended mid-line made the
  rest of that line a heading. On 0.7.7 a document cut inside a fence listed
  `Preamble` and `fake heading inside code fence`; it now lists `Preamble`,
  `Real Section One` and `Real Section Two`. Under
  `delivery_format: "structured"`, SELECTIVE and HYBRID also returned a
  response unchanged whenever its character count met the budget, although
  JSON escaping can take the serialized result past it; they now pass it
  through only when the serialized result fits, and otherwise build a table or
  fall back to progressive delivery. A structured hybrid table that does not
  fit is retried with a shorter head, down to `min_head_chars`, before falling
  back. (#1354, #1347)
  **Behavior change**: a legacy hybrid table of contents lists different
  headings, the real ones, when the head cut lands in a fence or mid-line.
  Structured SELECTIVE/HYBRID responses whose serialized form exceeds the
  budget no longer pass through, and return `budget_exceeded` at a budget
  where no frame fits.

- Under `delivery_format: "structured"`, a PROGRESSIVE call whose progressive
  store fails, or whose credential-bearing response a persistent pending store
  refuses (#1148), is now held to the serialized result budget. It used to
  return the whole cleaned response however large it was (5485 serialized
  characters at a 1600-character budget, as reported). A passthrough that does
  not fit is now replaced by the boundary-aware truncation the SELECTIVE/HYBRID
  degrade uses (#1367), shortened until it fits, and `budget_exceeded` is
  returned when no truncation does. A passthrough that fits is unchanged, and
  legacy delivery still returns the full response. The metrics labels
  (`progressive→passthrough_on_error` / `→passthrough_on_sensitive`) and the
  cache exclusion are unchanged. (#1375, #1368)
  **Behavior change**: in structured delivery this degrade is no longer
  zero-loss when the response is over the budget; the agent gets a truncation,
  with no key to read the rest, since the store that would hold it failed.

- Under `delivery_format: "structured"`, the truncation a SELECTIVE or HYBRID
  call degrades to when its pending-store write fails, or when a persistent
  store refuses a credential-bearing response (#1148), is held to the
  serialized result budget. It was returned whenever it met the character
  budget, and JSON escaping could take it past the serialized one. It is now
  measured as the plain MCP result; when it does not fit, a shorter
  truncation that does is searched for, and `budget_exceeded` is returned
  when none fits. Legacy delivery, and a structured truncation that already
  fits, are unchanged. (#1367, #1358)
  **Behavior change**: in structured delivery this degrade returns a shorter
  truncation, or `budget_exceeded`, where it used to return an over-budget
  success.
- The surfacing auto-tuner no longer adjusts a tool's `min_score` on a call
  where LTM retrieved nothing (an empty result, or only pinned blocks). Such a
  batch carries no RRF reference, so the tuner fell back to the configured
  `auto_tune_score_ceiling` (`0.05`, above the two-leg reference `2/61`): it
  could raise the stored value toward that ceiling, or lower a stored value
  above the reference by one step from where it was, where an RRF batch steps
  down from the reference. Either way it marked the feedback as read, so the
  next RRF batch did not act on it. Later RRF batches already filtered with
  the tuned value capped at their reference, and an empty batch has nothing to
  filter; what was wrong is the stored value `stm_surfacing_stats` shows. That
  feedback now waits for the next non-empty batch that tunes. (#1374, #1346)
  **Behavior change**: with `auto_tune_enabled` on (the default), the
  `min_score` stored for a tool, and shown by `stm_surfacing_stats`, no
  longer moves on an empty or pinned-only batch; feedback that arrived before
  such a batch is applied by the next non-empty batch that tunes.
- Surfacing no longer runs on a query that matches a credential or PII
  pattern. The engine used to replace such a query with `sha256:<16-hex>` and
  carry on: it claimed a rate-limit slot, sent a live LTM search (or
  `context_compose`) for the digest, and injected whatever came back. Run
  against the 0.7.7 sources with a stub LTM, a call whose arguments read
  `api_key=demo_secret_value` returned with a `<surfaced-memories>` block
  appended. The call now ends before the relevance gate, the cache and any LTM
  work, as a new healthy skip, `sensitive_query`. A native-tool call that
  yields no query on its own (a `cd`-only command, or one under
  `min_query_tokens`) also no longer gets one because a secret appears in it.
  (#1353, #1344)
  **Behavior change**: such a call delivers nothing, Pinned Context included.
  No `surfacing_events` row is written and no webhook fires for it; its
  opportunity row keeps the query's digest and records
  `skip:sensitive_query`. `stm_admin(action="surfacing_stats")` shows a
  new `sensitive_query` skip reason.
- Surfacing checks a call's raw inputs for sensitive content before any
  extraction route reshapes them. The check ran on the extracted query, and
  tokenizing a path or pattern argument, or rendering a `query_template`,
  could take a secret apart first: on 0.7.7 a proxied call with
  `file_path: "notes/ghp_<36 characters>/setup.md"` produced the query
  `notes ghp <36 characters> setup md`, which the scan passed, so it was
  searched and stored like any other query. The server and tool names, the
  template and every argument string, nested ones included, are now scanned
  first. On a match, a route that yields a query returns the raw inputs in its
  place, so the engine sees the secret whole and skips the call as
  `sensitive_query`; a route that yields no query still yields none. A query
  the agent supplies (`context_query`, `_context_query`), which is used when
  the tool has no template, is taken as given as before and is not part of
  this check. (#1357, #1344)
  **Behavior change**: a proxied call whose query comes from a
  `query_template` or from the arguments no longer surfaces when a credential
  or an email address appears anywhere in its arguments, even in one the
  query would not have used. A call with an agent-supplied query still
  surfaces on that query when the query itself is clean.
- A native-tool (hook) query made only of path tokens needs one token fewer
  than `min_query_tokens`: `max(1, min_query_tokens - 1)`, 2 at the default.
  Path tokenizing drops extensions, ids and structural directories, so a Read
  of a shallow file fell under the floor and surfaced nothing: on 0.7.7
  `tests/test_server_tools.py` and `/etc/hosts` gave no query, and they now
  give `server tools` and `etc hosts`. A command, a description or a
  Grep/Glob pattern that contributes a token keeps the full floor, and a
  one-token Read such as `CHANGELOG.md` is still skipped. (#1350, #1325)
  **Behavior change**: more Reads surface memories at the default settings,
  among them the `/etc/hosts` Read that the 0.7.7 upgrade notes named as one
  that surfaces nothing. The floor follows `min_query_tokens`, so raising
  that setting tightens Reads again.
- A shell command that names a temp directory by itself no longer puts that
  directory's words into the hook query. A whitespace word that is exactly
  `/tmp`, `/private/tmp`, `/var/folders` or `/private/var/folders` (with any
  trailing slashes, bare or in one pair of matching quotes) now yields no
  tokens: on 0.7.7 `find ~ /private/tmp -name notes.md` gave the query
  `private tmp notes`, and it now gives none, `notes` alone being under
  `min_query_tokens`. (#1343, #1341)
  **Behavior change**: such a command gives a shorter query, or none, and a
  hook call with no query surfaces nothing.

- A SELECTIVE/HYBRID call cancelled while its compress runs off-thread (a
  relevance scorer that does blocking I/O, such as the embedding scorer) now
  keeps its pending store open until that worker finishes. During shutdown the
  cancelled call used to release the store at once, so a SQLite pending store
  was closed under the still-running worker and its write failed
  (`SQLitePendingStore not initialized`), unseen because nobody awaited the
  cancelled call. A queued job that no worker has picked up by then is
  released without compressing. `SQLitePendingStore.close()` also waits for an
  operation in progress on the store instead of closing the connection under
  it. (#1373, #1369)
  **Behavior change**: when such a call is cancelled during shutdown, its
  selection is now written and the SQLite pending store closes once the worker
  finishes, rather than the store closing first and the write failing;
  `stop()` can wait for one store operation already in progress.

- A SELECTIVE/HYBRID selection now expires by the `pending_ttl_seconds` it
  was published under — the `ttl_seconds_remaining` its table of contents
  reported — even when tools with a different TTL share its pending store
  (the in-memory default, or one `pending_store_path`). A call from a
  shorter-TTL tool no longer deletes a longer-TTL tool's selections early, and
  `stm_proxy_select_chunks` no longer expires a selection by whichever TTL was
  resolved last for the store, in either direction. A successful selection
  still renews the TTL, under the selection's own value. The SQLite pending
  store gains a nullable `ttl_seconds` column, added on first open.
  (#1372, #1370)
  **Behavior change**: selections written before this change (rows already
  in a SQLite pending store at upgrade, or written by an older process
  sharing the file) carry no TTL of their own. `stm_proxy_select_chunks`
  expires them by the `pending_ttl_seconds` of the configuration that first
  opened that store in this process, rather than the one resolved last, and
  one that keeps being selected stays judged that way. An older process
  sharing the file still expires every row by its own TTL, so instances
  sharing a `pending_store_path` should be upgraded together.

- SELECTIVE and HYBRID keep one pending store per backend (in-memory, or
  each SQLite `pending_store_path`, compared after resolving it, so two
  spellings of one file share a store), as progressive delivery does since
  #1362. A TOC `selection_key` no longer stops resolving because a
  SELECTIVE/HYBRID call on a server with a different `selective` block — or
  none — ran after it, or because a reload changed the block.
  `stm_proxy_select_chunks` looks the key up in every open store and then in
  the configured SQLite stores not opened yet, so with a single SQLite
  pending store it now finds a selection persisted before a restart even
  after an in-memory SELECTIVE call ran first. The non-store `selective`
  fields (`json_depth`, `min_section_chars`, `max_pending`,
  `pending_ttl_seconds`) and the relevance scorer are applied per call, so a
  scorer change in a reload reaches the next SELECTIVE/HYBRID call. A
  selection write still in progress when a reload lands goes to the store,
  and evicts under the limits, that its own server and tool are configured
  for once a later SELECTIVE/HYBRID call has seen the reload; it no longer
  follows another server's call into that server's store. A store that does
  not hold the requested key is only read, without running expiry, so a
  SQLite store that another connection has locked does not fail a lookup for
  a key held in a different store. (#1371, #1365)
  **Behavior change**: selection keys handed out earlier keep resolving
  through a config reload or a call on another backend, where they used to
  answer "not found or expired"; the in-memory selective store is no longer
  emptied when a `selective` block changes. Tools that share one store but
  set different `max_pending` still trim it store-wide, each write under its
  own tool's limit; `pending_ttl_seconds` is per selection since #1370.

- Progressive delivery keeps one pending store per backend (in-memory, or
  each SQLite `pending_store_path`). A tool with no `selective` block no
  longer writes its progressive responses into another server's SQLite
  pending store, and a progressive key no longer stops resolving because a
  tool on a different backend — or with a different `selective` block —
  published after it. After a reload that removes a `selective` block with
  `pending_store = "sqlite"`, new progressive responses go to the in-memory
  store, while the SQLite store already open keeps serving the keys it holds
  (subject to their TTL and eviction). With a single SQLite pending store
  configured, `stm_proxy_read_more` now finds a key persisted before a
  restart even when an in-memory response was published first. (#1366, #1362)
  **Behavior change**: a progressive key handed out earlier keeps resolving
  through a config reload or a publication on another backend, where it
  used to answer "not found or expired"; progressive responses from tools
  without a SQLite `selective` block are no longer stored on disk.

- With `use_daemon` on, surfacing classifies the shared daemon's answers to
  its context-compose request the way it already classified them for legacy
  search. A daemon that is not running is reported as starting, after one
  spawn request and no second request in the same call; a daemon whose
  handshake is present but which does not answer gets a respawn request and
  counts as LTM unavailable; a busy daemon is load shedding and no longer
  counts toward the surfacing circuit breaker; an expired request is a
  timeout. On the direct LTM connection, a failed reconnect is no longer
  retried a second time within the same call. A daemon compose item whose id
  is not UTF-8-encodable is dropped instead of failing the whole response.
  (#1355, #1346)
  **Behavior change**: `stm_admin(action="surfacing_stats")` counts a busy
  daemon under `daemon_busy`, an unanswering one under `ltm_unavailable` and
  an expired request under `error_timeout` where it used to count
  `ltm_call_failed`, and the "LTM declared context_compose … but the call
  failed" warning no longer appears for them. The durable fault counts
  `mms stats` shows record an unanswering daemon as `ltm_unavailable` and an
  expired request as `error_timeout` instead of `ltm_call_failed`, and no
  longer record a busy daemon at all. A daemon that is not running was
  already counted as `daemon_starting` and recorded no fault; that call now
  makes one request and one spawn request where it made two of each.
- A credential written directly against Korean, Japanese or Chinese text is
  no longer missed by the privacy scan. Ten of the twenty credential patterns
  (npm, AWS access key id, JWT, the newer OpenAI and Anthropic keys, GitHub
  `gho_`/`ghu_`/`ghs_`/`ghr_`, Google API, GitLab, Hugging Face and PyPI
  tokens) were anchored with a word boundary that counts Hangul, kana and Han
  characters as part of a word, so a token with such text directly in front
  of it, or with a particle attached behind it (`키 AKIA…를 사용한다`),
  matched nothing. Every gate that reads the scan treated that text as clean,
  among them LLM compression and extraction routing, the response cache, LTM
  auto-indexing and fact persistence, tool-metadata eligibility, the
  selection log, and the surfacing query guard, which searched and persisted
  such a query. The boundaries now count only ASCII letters, digits and `_`
  as word characters, the same strings memtomem LTM uses (memtomem#3298).
  Nothing changes for a token between ASCII neighbours; a token directly
  after an accented Latin letter is now matched too. The email rule, which
  only STM has, ended the same way, so an address with a particle attached
  (`user@example.com을`) was not PII. It now is, and the storage gates treat
  it as they already treated an address between ASCII neighbours: the
  response cache does not store it, auto-indexing skips it, the selection
  log drops a line carrying it, and a surfacing query carrying it is skipped
  as `sensitive_query`.
  Upgrading from 0.7.7 or earlier already empties the response
  cache; a cache written by a later build drops, on its first open, the
  responses the old patterns let through. (#1378)
  **Behavior change**: text the old patterns passed as clean is now treated
  as sensitive by every gate above: a credential directly against Hangul,
  kana, Han or an accented Latin letter, and an email address with a particle
  attached. Under the default `exposure.profile` `strict`, an upstream tool
  whose description, schema or override carries such a credential is now
  withheld from `tools/list` as `sensitive_metadata` (`review` advertises it
  with a risk penalty): on 0.7.7 a description reading
  `배포 키 AKIAIOSFODNN7EXAMPLE를 사용한다` was advertised, and it is now
  withheld. An email address in tool metadata does not withhold a tool,
  before or after. Two inputs are refused where 0.7.7 accepted them: an OTLP
  `endpoint` such as `https://collector.example/v1/user@example.com을/traces`
  fails config validation, also with `enabled: false`, and
  `mms selection replay --dataset` exits 1 with "dataset matched
  sensitive-content patterns" on a dataset carrying such text; remove the
  credential or address from the endpoint or the dataset. One case goes the
  other way: a JWT whose third segment is only
  hyphens from its eighth character on, directly before a non-ASCII word
  character (`….abcdefg-가`), matched before and no longer does, so those
  gates treat it as clean.
- `mms stats` and the compression summaries stay available when a metrics sum
  passes the 64-bit integer range. The readers summed rows with `SUM`, which
  raises "integer overflow", and that error turned the whole result into
  `available: false`; the statement is now re-run with float sums only when
  that overflow occurs, so a database that never overflows keeps exact integer
  sums. Repairing the metrics schema markers no longer
  invents a loss either. The documented repair (`DELETE FROM metrics_meta`)
  also erased the rollup markers, and the next open counted every rolled-up
  row as lost and printed a false "Incomplete before" warning. The count is
  now taken only on a first installation and recorded as unknown otherwise,
  which the CLI shows as "Possibly incomplete before …", and the documented
  repair clears only the `schema_fingerprint` key. (#1356, #1348)
  **Behavior change**: on a database whose sums overflow, `mms stats` reports
  totals where it reported the statistics as unavailable. After the rollup
  markers have been erased it prints "Possibly incomplete before …" where it
  printed "Incomplete before …" with a row count.
- The tool profiles behind `stm_tuning_recommendations` are read in one
  statement, so every field of a profile comes from the same snapshot.
  `call_count`, the p95 and the strategy counts came from three statements,
  and a write landing between them gave a profile whose fields disagreed. A
  count tie between two strategies goes to the label that sorts last, which
  is what the old statements returned without saying so. (#1360, #1348)
  **Behavior change**: a profile read while calls are being recorded no
  longer combines counts from different moments, so a recommendation built
  from it can differ from one 0.7.7 built at the same time.

## [0.7.7] — 2026-11-05

### Upgrade notes

- **Surfacing drops retrieved `claude-plans` and `codex` results** on every
  call, hook or proxied (Pinned Context is exempt), and a native-tool hook call
  with no pinned namespace, whose `cwd` is in a repository (or, when `git`
  cannot answer, a directory) Claude Code has a project directory for,
  searches only that repository's `claude:` and `shared:` namespaces and
  `default`. Native-tool queries are built
  differently, and one under `min_query_tokens` is skipped instead of padded
  with the tool name, so some Reads that surfaced memories on 0.7.6 surface
  nothing. `MEMTOMEM_STM_SURFACING__EXCLUDE_NAMESPACES='[]'` and
  `MEMTOMEM_STM_SURFACING__PROJECT_SCOPE_FROM_CWD=false` restore 0.7.6's
  namespaces; how queries are built has no switch. Proxied MCP tools build their
  queries as before. (#1326)
- **The metrics database keeps daily totals indefinitely.** The first time a
  0.7.7 metrics writer (the MCP server, `mms hook` or `mms tune`) opens it, it
  adds a `proxy_metrics_daily` table and a trigger that folds every row
  trimmed from `proxy_metrics` into it, also when an older STM sharing the
  file trims. To reset the history, delete the rows of `proxy_metrics`, then
  of `proxy_metrics_daily`. (#1327)
- **`mms health --json` `servers` includes upstreams defined only by
  environment variables**, and each probe uses the env-overridden entry. A
  non-object server entry in the file exits 0 as an invalid config instead of
  1. (#1322)
- **With an invalid proxy config file, `mms stats` reads the
  environment-derived config** instead of built-in defaults, so a DB moved by
  an environment variable is the one it reads. (#1319)
- Output changes: `mms stats` adds per-source lines, a Progressive delivery
  section and a window line, and `--json` adds `compression_by_source` and
  `progressive` (#1319) and `compression_scope` (`retained`, or `all_time`
  with `--all-time`) (#1327); `mms status` closes with a different hint when the
  runtime configuration is invalid (#1320); `mms list` with no upstreams
  (#1318) and `stm_admin(action="proxy_stats")` once a live call is recorded
  (#1323) gain lines; `mms import --help` gains examples (#1332).
  `TokenTracker.get_summary()` gains `latency_samples`.

### Added

- `mms import --help` shows preview, apply and verification examples, with
  the registry destination and project-config acknowledgement explained. (#1332)
  **Behavior change**: `mms import --help` output is longer; the command's
  options and behavior are unchanged.

- `mms stats --all-time` reports compression totals that survive the
  per-source `proxy.metrics.max_history` trim. A database trigger folds every
  row deleted from `proxy_metrics` into a never-pruned `proxy_metrics_daily`
  table (UTC day × source × server × tool, with the same accounting classes
  the retained summary distinguishes), and all-time totals are those rows
  plus the retained ones. Rows trimmed by an older STM version sharing the
  file are counted too, since the trigger lives in the database. The rollup
  is installed the first time a metrics writer of this version (the MCP
  server, `mms hook` or `mms tune`) opens the database; `mms stats` opens it
  read-only and never installs it. Rows trimmed before then
  are not recoverable, and the output says from when the totals may be
  incomplete and how many rows were already lost. Progressive-read and cache
  counters are not covered yet (#1316). To reset the history, delete the rows
  of `proxy_metrics` and then of `proxy_metrics_daily`; do not drop
  `proxy_metrics_daily` while its trigger exists. (#1327, #1316)
  **Behavior change**: a metrics writer of this version adds the table and the
  trigger to the metrics database, so trimmed rows are kept as daily totals
  whether or not `--all-time` is ever used; they stay after a downgrade.
  `mms stats --json` gains `compression_scope`: `retained`, or `all_time`
  with `--all-time`.

### Changed

- Native-tool hook calls (`mms hook` for Bash, Read, Grep and Glob) surface
  the current repository's memories and build their queries from the paths
  and command words that matter. In a replay of 1,872 hook events, 72.4% of
  the injected chunks that could be traced came from other projects'
  memories, `claude-plans` or `codex`. (#1326, #1335, #1336, #1324, #1334)
  - **Repository scope**: with the new `surfacing.project_scope_from_cwd`
    (default `true`), a hook call that carries `cwd` and has no pinned
    namespace searches only `claude:<slug>` for each git worktree of the
    repository holding `cwd` and for `cwd` itself,
    `shared:<repository directory name>` (left out when the name contains
    `,` or `*`) and `default`. When `git` cannot answer (not installed, not
    a repository, timed out), the repository is the nearest directory
    holding a `.git` directory, or `cwd` itself, so a directory outside git
    is scoped too. It applies only when Claude Code has a project directory
    for one of those paths; otherwise the call searches every namespace as
    before. A pinned namespace (`default_namespace` or
    `context_tools.<tool>.namespace`) wins over the scope.
  - **Excluded namespaces**: the new `surfacing.exclude_namespaces` (default
    `["claude-plans", "codex"]`, fnmatch patterns) drops matching results
    and their context-window neighbours on every surfacing call, hook or
    proxied. Pinned Context is exempt.
  - **Queries**: paths are made relative to `cwd` and lose their home or
    temp prefix, id-like segments, `src` / `lib` / `tests` / `packages` and
    the extension; a path argument outside `cwd` under Claude Code's own
    temp root (`/tmp/claude-<uid>`), `/var/folders` or
    `/private/var/folders`, or `$TMPDIR` yields nothing. Shell commands are read segment by segment, and
    a `cd`, inline Python or a segment naming a temp path outside `cwd`
    contributes nothing. Native-tool queries are no longer padded with the
    tool name. With `cwd` `/Users/u/work/repo`, a Read of
    `src/pkg/surfacing/context_extractor.py` under it queried
    `Users work repo src pkg surfacing context extractor py` on 0.7.6 and
    queries `surfacing context extractor` now. Proxied MCP tools build their
    queries as before. Details: `docs/surfacing.md`.

  **Behavior change**: when the scope applies, a hook call searches only the
  namespaces listed above, and no surfacing call injects a retrieved
  `claude-plans` or `codex` result. A native-tool query under
  `min_query_tokens` is skipped instead of padded, so a Read of `/etc/hosts`
  or of a top-level file such as `CONTRIBUTING.md` surfaces nothing (#1325).
  `MEMTOMEM_STM_SURFACING__EXCLUDE_NAMESPACES='[]'` and
  `MEMTOMEM_STM_SURFACING__PROJECT_SCOPE_FROM_CWD=false` restore 0.7.6's
  namespaces. How queries are built has no switch; lowering
  `min_query_tokens` keeps shorter ones.
- `mms stats` no longer hides one source's savings behind another's volume.
  When rows from both proxied MCP tools and `mms hook` are present, each
  source gets its own line and ratio under the aggregate, which keeps its
  shape and meaning. A new **Progressive delivery** section reads the
  progressive-reads table read-only and reports chars produced against chars
  delivered to the agent (every recorded read counts, so rereads can push the
  ratio above 100%) and the oldest retained row; it replaces the pointer to
  `stm_admin(action=progressive_stats)`. `--tool` filters it; `--source` still
  scopes only the compression rows. The text and `docs/cli.md` no longer say
  "all-time totals": a window line names `proxy.metrics.max_history` (per
  source) and `proxy.progressive_reads.retention_days`. `--json` adds
  `compression_by_source` (`null` when `--source` is given) and `progressive`;
  existing keys keep their names and meanings. (#1319, #1316)
  **Behavior change**: the human-readable `mms stats` output gains the
  per-source lines, the Progressive delivery section and the window line, and
  `--json` gains `compression_by_source` and `progressive`.
- **Behavior change**: with an invalid proxy config file, `mms stats` now
  reads the environment-derived config the server keeps in that case instead
  of built-in defaults. A DB moved by an environment variable is the one it
  reads, and the `Enabled` / `Servers` lines (`enabled` / `servers` in
  `--json`) report the environment's values. (#1319)
- `mms list` now ends its empty-state message with "Run `mms add` (or
  `mms init`) to register an upstream.", the hint `mms status` prints,
  when the runtime configuration is valid. It stays silent when the file
  fails validation or the proxy environment is invalid, since adding an
  upstream is not the fix there. **Behavior change**: the human-readable
  `mms list` output gains one line when no upstream servers are configured;
  `--json`, `mms prune` and `mms health` are unchanged. (#1318, #1313)

### Fixed

- `mms status` no longer ends with "Run `mms add` (or `mms init`) to register
  an upstream." (empty file) or "Run `mms list` … `mms health` …" (file with
  servers) when the runtime configuration keeps the server from starting —
  for example `MEMTOMEM_STM_PROXY=[]`. Its closing line now says to fix the
  runtime configuration named in the warning above. `--json` is unchanged.
  (#1320)
  **Behavior change**: with an invalid runtime configuration, the last line of
  the human-readable `mms status` output differs.
- `stm_admin(action="proxy_stats")` prints its latency percentiles. The row
  read a key the tracker does not publish, so it never appeared. The figures
  are the clean, compress and surface timers of each successful live call,
  summed: surfacing's LTM lookup is in them and the upstream tool fetch is
  not, so they are not tool latency. (#1323, #1315)
  **Behavior change**: once a successful live call has been recorded, the
  output gains a `Stage latency:   p50=… p95=… p99=… ms` row and a line under
  it saying what the figures cover; after more than 10,000 live calls that
  line also names the window (`; last 10000 calls`). `TokenTracker.get_summary()`
  gains `latency_samples`, the number of calls the percentiles cover.

- `mms health` probes the configured upstreams with environment overrides
  applied: the config file overlaid with `MEMTOMEM_STM_PROXY` /
  `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS…` settings, the same map `mms doctor`
  checks since #831 (the two now share one helper). It read the file alone,
  so an env-only upstream was never probed (an otherwise empty file printed
  "No upstream servers configured."), and an env-overridden field such as
  `command` was probed with the file's value. When the runtime configuration
  or that overlaid snapshot fails validation, it still probes the file's
  servers; when the file health read first no longer validates once
  overlaid (for example, it was edited before the runtime read), that is now
  reported invalid, as doctor already did. Probing does not depend on
  `enabled`. (#1322)
  **Behavior change**: `mms health --json` `servers` now includes env-only
  upstreams, and each probe uses the env-overridden entry; `config_valid` /
  `config_error` also reflect that overlaid snapshot. A non-object server
  entry in the file (`"upstream_servers": {"bad": 7}`) is skipped instead of
  crashing health with an `AttributeError` (exit 1 → exit 0, reported as an
  invalid config).

- The holdout-trial extractor (`scripts/stm_trial.py`, repository only) decides
  which transcript paths can be keyed without a `cwd` by the same rule
  collection uses for memory sources, now shared as
  `grams.fully_qualified`. It used `os.path.isabs`, which on Windows with
  Python 3.12 accepts a rooted path without a drive (`\notes\a.md`): such a
  path was keyed although collection never keys one, and a Bash `cd \dir`
  replaced the working directory with the driveless `\dir` instead of keeping
  its drive. macOS / Linux extract the same rows as before. On Windows with
  Python 3.13+, drive-qualified, UNC, driveless and relative paths are judged
  as before; only malformed spellings such as `/:/` can differ. (#1339, #1337)
  **Behavior change**: none external — the script ships only in the
  repository, and its extracted rows change only on Windows.

## [0.7.6] — 2026-11-02

### Changed

- The README architecture diagram is an SVG image
  (`docs/assets/architecture.svg`) instead of a plain-text drawing, so it
  scales to phone width instead of scrolling sideways, and it carries a
  light and a dark palette chosen by `prefers-color-scheme`. The image is
  referenced by its `raw.githubusercontent.com` URL on `main`, since PyPI
  cannot resolve a relative path; its alt text describes the same flow.
  (#1308)

## [0.7.5] — 2026-11-01

### Upgrade notes

- **Nothing changes at runtime.** The wheel's metadata states the license as
  `License-Expression: Apache-2.0`; 0.7.4 used the `License` field and the
  `License :: OSI Approved :: Apache Software License` classifier, which
  0.7.5 no longer carries. A license scanner that reads only those two finds
  no license. Building from the sdist needs `hatchling>=1.27`, which build
  isolation installs on its own; a build with `--no-build-isolation`, as
  distribution packagers run, must provide it. (#1305)

### Changed

- The PyPI project page renders the whole README and carries fuller
  metadata. The architecture diagram is plain text instead of a Mermaid
  block that PyPI showed as source, the license and CLA links are absolute,
  the Python badge reads the supported versions from PyPI, and the summary
  names MCP. The license is declared as the SPDX expression `Apache-2.0`
  (PEP 639), the project links gain Documentation and Changelog, and the
  classifiers gain `Environment :: Console`, `Python :: 3 :: Only` and
  `Typing :: Typed`. PyPI shows it from this release. (#1305)
  **Behavior change**: none at runtime. The package metadata states the
  license as `License-Expression: Apache-2.0` instead of the `License` field
  and the `License :: OSI Approved :: Apache Software License` classifier,
  which license scanners that read only those two no longer find.

## [0.7.4] — 2026-11-01

### Upgrade notes

- **Under an absolute `CLAUDE_CONFIG_DIR`, discovery, `mms import`, `mms
  host`, `prune` and `eject` use `$CLAUDE_CONFIG_DIR/.claude.json`** instead
  of `~/.claude.json`, so they list the Claude Code user and project servers
  Claude Code uses, and `eject` restores entries there where 0.7.3 refused.
  (#1271, #1287)
- **When STM cannot tell which file Claude Code reads its config from, it
  reads no Claude Code user or project servers,** and `eject` to a Claude
  Code user or project target refuses. `init`, `add --from-clients` and
  `prune` print a note saying so, `mms host` reports `not_inspected`, and
  `mms import` prints no note. `<cwd>/.mcp.json` is still read and ejected
  to. This covers a `CLAUDE_CONFIG_DIR` that is relative, empty or has a `.`
  or `..` component, a set `CLAUDE_CODE_CUSTOM_OAUTH_URL`, a `HOME`
  (`USERPROFILE` on Windows) that is unset or fails the same test as
  `CLAUDE_CONFIG_DIR`, and any legacy `.config.json`
  in Claude Code's config directory, or one STM cannot check. That includes
  an empty `~/.claude/.config.json` beside `~/.claude.json`, where Claude
  Code reads `~/.claude.json` and 0.7.3 read it too. Remove an empty legacy
  file you do not use. (#1271)
- **The Claude Code project entry is the repository root's.** From a
  subdirectory STM reads the root's entry instead of the subdirectory's, and
  in a linked worktree, a submodule or behind a symlinked `.git` it reads
  none. `eject` of a Claude Code project server recorded from such a
  directory refuses, even with `--force`; restore it manually from
  `upstream_servers.<name>.origin.original`. A server `mms import` recorded
  from a subdirectory's own entry, and found in no other host config, shows
  as `removed_at_host` when `mms host status` runs from that subdirectory,
  and `mms host sync --apply` removes it from the registry once confirmed.
  Review the sync plan before confirming. (#1271)
- **A standalone `mms prune` whose plan is entirely manual-only prints the
  rows and exits 0** instead of asking to confirm, or exiting 1 without a
  TTY. `--json` still requires `--yes` or `--dry-run`. (#1287)
- **`mms host sync --apply` keeps registry entries whose Claude Code config
  was not read,** reporting them as `not_inspected` instead of removing them.
  `host status|scan|sync --json` gain `not_inspected` fields. (#1271)
- **The Claude Code plugin-server note and `doctor`'s `plugin_bypass`
  warning can end with a sentence saying `/mcp` disables were not read,**
  and the `--json` documents of `init`, `add --from-clients` and `prune`
  gain `plugin_bypass_disables_unread` (`"no_key"`, `"no_config"` or
  `null`). (#1289, #1294)

### Added

- The `--json` documents of `init`, `add --from-clients` and `prune` carry
  why `/mcp` disables were not read next to `plugin_bypass`, as
  `plugin_bypass_disables_unread` (`"no_key"`, `"no_config"` or `null`), so
  a consumer can tell that a listed server may be one already disabled.
  `init --json` prints no note, so this key is the only place it gives the
  reason. `null` records no reason, not a completed check. The rows keep
  their five keys.
  (#1294)
  **Behavior change**: those `--json` documents gain the
  `plugin_bypass_disables_unread` key.

### Fixed

- The Claude Code plugin-server note (`init`, `add --from-clients`, `prune`,
  `import`, `host status|scan|sync`) and `doctor`'s `plugin_bypass` warning now
  say when STM did not read `/mcp` disables for the current directory — in a
  linked worktree, a submodule or behind a symlinked `.git`, or when STM
  cannot tell which file Claude Code reads its config from — so a listed
  server may be one you already disabled. The `plugin_bypass` JSON rows are
  unchanged. (#1289, #1271)
  **Behavior change**: in those cases the note and the `doctor` warning text
  gain that sentence.
- STM reads Claude Code's config file and project entry the way Claude Code
  does. Discovery, `mms import`, `mms host status|scan|sync`, `prune`, `eject`
  and the `/mcp` disable check read `$CLAUDE_CONFIG_DIR/.claude.json` when
  `CLAUDE_CONFIG_DIR` is an absolute path (before, the disable check read
  nothing there, `eject` refused, and the rest read `~/.claude.json`), and
  the project entry Claude Code uses for the current directory: the
  repository root from a subdirectory (discovery, import, host and prune
  read the subdirectory's own entry, which Claude Code does not use; the
  disable check already used the root's). With `CLAUDE_CONFIG_DIR` nonempty,
  `mms prune` and `--prune` matched and backed up the `~/.claude.json` entry
  while `claude mcp remove -s user|local` deleted the same name from
  `$CLAUDE_CONFIG_DIR/.claude.json`, and from a subdirectory a stale entry
  could be matched while the repository root's was removed; both now act on
  one entry. (#1271, #1287)
  **Behavior change**: under an absolute `CLAUDE_CONFIG_DIR`, these commands
  list and act on the Claude Code user and project servers in
  `$CLAUDE_CONFIG_DIR/.claude.json`, not those in `~/.claude.json`, and
  `eject` restores Claude Code user and project entries (0.7.3 refused).
  When STM cannot tell which file Claude Code reads — a `CLAUDE_CONFIG_DIR`
  that is relative, empty or has a `.` or `..` component, a set
  `CLAUDE_CODE_CUSTOM_OAUTH_URL`, a `HOME` that is unset or fails the same
  test, or any legacy
  `.config.json` in Claude Code's config directory, even an empty one beside
  `~/.claude.json`, or one STM cannot check — it reads no Claude Code user or
  project servers (`init`, `add --from-clients` and `prune` print `Note:
  Claude Code user and project servers were not read: …`), and `eject` to
  a Claude Code user or project target refuses;
  `<cwd>/.mcp.json` is unaffected. From a subdirectory the repository root's
  project entry is read instead of the subdirectory's; in a linked worktree,
  a submodule or behind a symlinked `.git` no project entry is read, and
  `eject` of a project server recorded there refuses, even with `--force`.
  A server imported from a subdirectory's own entry and in no other host
  config becomes `removed_at_host` in `mms host status` run from there. A
  standalone `mms prune` whose plan is entirely manual-only (Cursor rows)
  prints the rows and exits 0 instead of asking to confirm, or exiting 1
  without a TTY; `--json` still requires `--yes` or `--dry-run`.
- `mms host sync --apply` no longer deletes registry entries whose Claude
  Code host config was not read: STM could not tell which config file or
  project entry is in use, or that file or `<cwd>/.mcp.json` is not a
  readable JSON object. Those entries are `not_inspected` instead of
  `removed_at_host`, and are kept. (#1271)
  **Behavior change**: `host status --json` rows can carry the state
  `not_inspected` with a `reason`, and its `summary` gains `not_inspected`;
  `host scan --json` gains a top-level `not_inspected` list of skipped
  sources; `host sync --json` gains `plan.not_inspected` and
  `summary.not_inspected`.

## [0.7.3] — 2026-10-31

### Upgrade notes

- **STM no longer finds a program through the current directory.** A program
  reachable only through a relative, empty, drive-relative or root-relative
  `PATH` entry, or only from the current directory on Windows, is no longer
  found by STM, and the processes it starts inherit the hardened `PATH` unless
  their own configuration sets `env.PATH`. Configure an absolute command or a
  fully qualified `PATH` instead. (GHSA-hqh4-75hx-xq46)
- **`mms init`, `mms add --from-clients` and `mms prune` run
  `claude plugin list --json`** in the current directory when `claude` is on
  `PATH` (about 0.6 s), report the plugin MCP servers that bypass STM, and
  gain a `plugin_bypass` array in their `--json` documents.
  `MMS_NO_HOST_PROBE=1` skips the listing. (#1108)
- **Host setup, import, registry and doctor commands can run optional host
  CLI listings that make network requests;** `MMS_NO_HOST_PROBE=1` skips
  them. Init, add-from-clients and prune JSON gains `codex_extra_servers`.
  `mms doctor` adds a WARN row for enabled Codex registrations and for Claude
  Code plugin servers outside STM, so `doctor --json` can report `"status":
  "warn"` where it reported `"pass"`; the exit code still changes only on a
  FAIL. (#1269, #1108)
- **`mms eject` refuses an unreadable or malformed target config even with
  `--force`,** and automatic Claude user/project eject refuses a nonempty
  `CLAUDE_CONFIG_DIR`. Restore manually from
  `upstream_servers.<name>.origin.original`. (#1273)
- **An eject whose post-restore verify cannot read the host config, or finds
  no entry there, keeps the STM entry even with `--accept-schema-loss`,** and
  reports a failed row. (#1282)

### Security

- STM no longer finds the programs it starts by bare name through the current
  directory. At startup it drops `PATH` entries that are not fully qualified
  (relative, empty, drive-relative or root-relative) and, on Windows, sets
  `NoDefaultCurrentDirectoryInExePath`; an empty or absent `PATH` becomes the
  platform default without its current-directory entry. Processes STM starts
  inherit the hardened `PATH`, except a server whose configuration sets its own
  `env.PATH` (an upstream, the toolgraph consult server), which is used as
  given. (GHSA-hqh4-75hx-xq46)
  **Behavior change**: a program reachable only through such a `PATH` entry, or
  only from the current directory on Windows, is no longer found by STM.
  Configure an absolute command or a fully qualified `PATH` instead.

### Fixed

- Host discovery ignores JSON decoder recursion failures, and direct host
  restore leaves the file unchanged when JSON cannot be decoded or re-encoded.
  (#1273)
  **Behavior change**: eject refuses unreadable or malformed target configs
  even with `--force`. Automatic Claude user/project eject also refuses a
  nonempty `CLAUDE_CONFIG_DIR`, whose active config layout STM cannot verify;
  restore manually from `upstream_servers.<name>.origin.original` instead.

- When `mms add --from-clients --prune` or `mms prune` removes an entry from
  a Claude Desktop config it has already discovered, and the file turns out
  to be nested too deeply to reread or rewrite, the entry is reported as a
  failed removal with the manual edit instead of exiting with a traceback;
  the file is left unchanged. On Python 3.12 a value about 1,500 levels deep
  elsewhere in the file triggered this. A config discovery cannot decode is
  still skipped without a note. (#1279)

- A host server entry holding a deeply nested value no longer crashes
  `mms init`, `mms add --from-clients` or `mms prune`. An entry too deep to
  copy is skipped during discovery with a note naming it, and the other
  servers in the same file are still offered; a skipped entry is never
  pruned. A value nested more than about 250 levels, past what
  `origin.original` can record, makes `mms init` and `mms add --from-clients`
  stop with an error naming the entry before anything is written
  (`mms add --json` reports `origin_too_deep`); `mms prune` still backs such
  an entry up and removes it. The prune backup
  log, the STM config writer and the `.mcp.json` registration writer report
  a value too deep to serialize instead of a traceback and leave their file
  unchanged. (#1280)

- `mms eject` on an entry whose stored `origin.original` (or its target host
  config) is nested too deeply now reports the entry as `cannot eject`
  instead of exiting with a traceback, in `--dry-run` and `--json` too; the
  STM entry and the host config are left unchanged. A depth failure during
  the restore itself is a failed row that keeps the STM entry, and with
  `--force` a payload too deep for `claude mcp add-json` is refused before
  the existing host registration is removed. The manual restore hint names
  where the value is kept instead of printing it. Import does not record a
  value this deep, so this takes a hand-edited STM config or a deep entry
  already present in the target host config. (#1282)
  **Behavior change**: when the post-restore verify cannot read or decode the
  host config, or finds no entry there at all, the entry is a failed row and
  stays in STM even with `--accept-schema-loss`. Both used to count as a
  schema mismatch, which that flag accepts, so the STM entry was removed
  without a verified host copy.

- `mms import` and `mms host status` / `scan` / `sync` skip a Codex
  `config.toml` nested too deeply to parse or holding an integer past
  Python's 4,300-digit limit, as they already skip a malformed one, instead
  of exiting with a traceback. `mms hook install` and `mms hook uninstall`
  refuse a host hook config that is nested too deeply to parse or rewrite
  ("refusing to modify it"), and on Python 3.12 and 3.13 report a config
  under a directory they cannot search as unreadable. With `--apply`, a
  backup or config write that fails (a read-only directory, a full disk) is
  reported as an error saying the config was not changed and, when the
  backup was written, where it is. Each of these used to exit with a
  traceback. (#1286, #1285)
  **Behavior change**: none external — every case changed here used to end
  in a traceback.

### Added

- Host setup, import, registry and doctor commands report enabled Codex MCP
  registrations outside each command's discovery, by name only. (#1269)
  **Behavior change**: optional host CLI listings can make network requests;
  set `MMS_NO_HOST_PROBE=1` to skip those listings. This does not disable other
  health checks or explicit host writes. Init/add-from-clients/prune JSON gains
  `codex_extra_servers` (list after a successful probe, null if unavailable).
  Registry JSON shapes are unchanged; successful `init --json` replays a
  failed-probe note on stderr while stdout remains a single JSON document.
  `mms doctor` reports those registrations, and Claude Code plugin servers
  that bypass STM, as WARN rows (`codex_extra_servers`, `plugin_bypass`), so
  its overall status can become `warn`; its exit code is unchanged.

- `mms init`, `mms add --from-clients` and `mms prune` now report the MCP
  servers that enabled Claude Code plugins register, which STM does not
  proxy: those servers live in the plugin rather than in any client config
  STM reads, so their tools reached the model directly and nothing said so.
  The note names each server as Claude Code shows it in `/mcp`
  (`plugin:<plugin>:<server>`) with its transport and the plugin's scope,
  and says how to route it through STM. Nothing from a server's command
  line, environment, headers or URL is printed. Plugin servers are not
  offered for import. (#1108)
  **Behavior change**: when `claude` is on `PATH`, these three commands run
  `claude plugin list --json` in the current directory (about 0.6 s), and
  their `--json` documents gain a `plugin_bypass` array, also on the
  `unknown_server` and `not_dual_registered` failures. They also read
  `~/.claude.json`: a server disabled in `/mcp` is left out when the disable
  sits under the project entry Claude Code uses, keyed by the repository root
  (the directory itself outside a repository). In a linked worktree, a
  submodule or behind a symlinked `.git`, or with `CLAUDE_CONFIG_DIR` set to
  a nonempty value, no disables are read, and disable data that cannot be
  read never hides a server. (#1268, #1271)
  A local- or project-scope install made in another, unrelated repository
  contributes no servers either, since Claude Code does not run them here;
  with a linked worktree, a submodule, Windows or a `GIT_DIR` override in
  play the install still counts. (#1270)

## [0.7.2] — 2026-10-29

### Upgrade notes

- **`mms selection replay` refuses a dataset that is sensitive once decoded**
  (`dataset matched sensitive-content patterns`, exit 1), such as a label
  written as `\u0070assword`; 0.7.1 ran it. Remove the matching text from the
  dataset. (#1240)
- **`mms daemon stop --all` exits 1 when `data_dir` exists but cannot be
  listed,** and stops none of the foreign daemons there; this config's own
  daemon is handled as before. `mms daemon status --json` reports
  `"foreign": null` with `"foreign_error"` there instead of `[]`. (#1249)
- **On Windows, a daemon from 0.1.38 or earlier that is not answering is shown
  as holding its lock** (`"lock": "held"`) instead of `"unknown"`. Exit codes
  are unchanged. (#1248, #1253)
- **The text `mms daemon status` `queue:` line ends with
  `pre_auth_evictions=<n>`.** Scripts parsing that line should allow the new
  field; `--json` is unchanged. (#1256)
- **A call made while the LTM connection is still starting waits for it,**
  within the surfacing timeout. From a Core that supports composition, it
  then gets Pinned Context and the adjacent window instead of legacy
  search. Calls through the shared daemon are unchanged. (#1257)
- **`mms tune` and `stm_admin` `tuning_recommendations` suggest different
  `max_result_chars` changes.** From `missing_example` feedback, they can now
  suggest a raise for a `progressive` tool under `delivery_format:
  "structured"`. They no longer suggest a cut for a tool whose dominant
  feedback, over three or more reports, is `missing_example`, nor any budget
  change for a tool inheriting a server token budget under
  `token_estimation_mode: "unicode"`. (#1239, #1262)

### Changed

- `mms tune` can now suggest a `max_result_chars` raise for a tool on the
  `progressive` strategy under `delivery_format: "structured"`, from
  `missing_example` feedback. Under structured delivery that budget caps the
  serialized size of each frame (the first one before optional supplements):
  on heavily JSON-escaped text, a first frame delivered 1898 of a 4000-char
  chunk under an 8000 budget and 3898 under 16000.
  The violation and ratio heuristics stay suppressed for such a tool: an
  explicitly progressive call records no violations, and the ratio leaves out
  every call that produced a frame, so a reduction would shrink frames it
  never measured. (#1239)
  **Behavior change**: `mms tune` and `stm_admin` `tuning_recommendations`
  can suggest a budget change for structured progressive tools, which they
  never did before. When `progressive.chunk_size` is what limits the first
  frame, applying it leaves that frame unchanged; continuations can still
  grow.

### Fixed

- `mms tune` no longer suggests cutting a budget under a reason that says to
  raise it. Its `missing_example` feedback heuristic suggested
  `max(p95, 16000)` without reading the current budget, and the ratio
  heuristic suggested a reduction beside it; `--apply` keeps the larger of
  the two, so a 50000-char budget was written down to 16000 for a tool whose
  agent reported missing examples. The feedback suggestion is now made only
  when it exceeds the current budget, which it shows as `current`, and that
  feedback holds back the ratio reduction. Separately, a tool inheriting a
  server token budget under `token_estimation_mode: "unicode"` gets no budget
  suggestions: its nominal budget is not what its responses ran under (5000
  nominal against 33333 for a 40000-char response), so a violation-driven
  "raise" to 32000 cut that response's budget once the per-tool write cleared
  the token budget. (#1262)
  **Behavior change**: `mms tune` and `stm_admin` `tuning_recommendations`
  suggest fewer `max_result_chars` changes. Those two cases are gone, and a
  `missing_example` suggestion that remains reports the budget it replaces
  instead of no current value.

- The selection-evaluation dataset loader now also checks the decoded dataset
  against the sensitive-content patterns, both as a whole and key by key and
  value by value. It checked only the file's raw text, so a label written with
  JSON escapes (`\u0070assword`) passed the check and reached the evaluator
  decoded. (#1240)
  **Behavior change**: `mms selection replay` refuses a `--dataset` whose
  decoded text matches those patterns (`dataset matched sensitive-content
  patterns`, exit 1), where 0.7.1 ran it.
- A proxied call that arrives while the LTM connection is still starting now
  gets Pinned Context and the adjacent context window. Surfacing chose between
  Core's context composition and legacy search before the LTM had reported
  what it supports, so such a call took legacy search without either, and
  dedup then held its match back for `surfacing.dedup_ttl_seconds`. The call
  now waits for that report, within the existing surfacing timeout. Calls
  through the shared daemon were not affected. (#1257)
  **Behavior change**: such a call waits for the LTM to finish starting,
  within the surfacing timeout, and then gets the composed context Core
  supports instead of legacy search results.
- The text `queue:` line of `mms daemon status` now shows
  `pre_auth_evictions=`, the connections the daemon closed before reading
  their auth frame. Only `--json` showed it, and those drops reach the hook as
  an unreachable daemon rather than `busy`. (#1256)
  **Behavior change**: the text `queue:` line gains a trailing
  `pre_auth_evictions=<n>` field; `--json` is unchanged.
- On Windows, a process that opens a fresh lock file just after another one
  has initialised and locked it now goes on to its usual lock-contention
  handling instead of failing to open it. A daemon that lost this race exited
  instead of retrying for the lock; `mms` writers reported the lock file as
  unopenable. (#1248, #1253)
  **Behavior change**: on Windows, when a daemon from 0.1.38 or earlier (which
  never writes that byte) is not answering on its recorded port, `mms daemon
  status` now shows it as holding its lock (`--json` `"lock": "held"`) instead
  of its lock not being checkable (`"unknown"`), and `mms daemon stop --all`
  reports it the same way. A daemon that answers is not probed and is listed
  as before. Exit codes are unchanged, and neither state lets `stop` remove its
  record.
- `mms daemon status` and `mms daemon stop --all` no longer report "no daemons
  under a different config" when `data_dir` exists but cannot be listed (for
  example, no read permission); the daemons there are reported as unknown.
  (#1249)
  **Behavior change**: in that case `mms daemon stop --all` exits 1 (it exited
  0) and stops none of the foreign ones, `mms daemon status --json` reports
  `"foreign": null` with `"foreign_error"` naming the error class (it reported `[]`), and
  `mms daemon status` prints a warning instead of no list. A `data_dir` that
  does not exist still reports none.

### Docs

- The reviewed-memory-resume guide installs memtomem-stm `>=0.2,<0.8`
  (was `<0.7`, which excluded 0.7.0 and 0.7.1), after its walkthrough was
  rerun on 0.7.1 with core 0.6.12. Its install step now sends an existing
  install that would cross 0.7.0 through the Upgrading runbook first. It also
  says what an unconfirmed `mms daemon stop` means, that `mms stats --json`
  reports totals to compare before and after the call, and that a read made
  before STM finishes connecting to Core lacks the Pinned contract and the
  adjacent snippets, with how to repeat it. A docs-sync test fails
  when the range stops admitting the release this checkout builds. (#1241)

## [0.7.1] — 2026-10-28

### Upgrade notes

- **`mms daemon stop` exits 1 when it cannot confirm a stop, and can wait up
  to 5 seconds longer for a signalled daemon (10 with `--all`).** After `sent SIGTERM`, scripts now get exit 0 only
  once that daemon finished shutting down. (#1238)
- **`mms daemon stop` exits 1 when this config's daemon lock is still held
  after a 5-second wait** — a daemon starting or shutting down — where it used
  to remove its record as stale and exit 0. `mms daemon restart` already
  exited 1 in that case; it now does so from the stop step. (#1245)
- **`mms daemon status --json` has new values.** This config's daemon can be
  `starting` or `unknown`, and a foreign daemon with an unreadable record is
  listed, with `pid`, `host` and `port` set to `null`, while its lock is held
  or cannot be checked. (#1245)

### Changed

- `mms daemon stop` exits 0 only when every daemon it acted on removed its
  handshake, none was running, or the record it found was stale. After a
  SIGTERM fallback it now waits for the same handshake removal the graceful
  path waits for; `--all` signals every foreign daemon that is still
  accepting first, then waits for all of them on one shared 5-second budget
  (#1245 adds the foreign daemons it does not signal to that wait). A pid that cannot be signalled
  keeps its handshake instead of having it removed as stale, and the stale
  cleanup message names the pid. **Behavior change**: exit 1, with the message
  on stderr, when a signalled daemon has not finished within the budget, when
  a pid cannot be signalled, and on Windows when a daemon that would need the
  signal fallback is still listening (this config's or, with `--all`, a
  foreign one), since Windows has no signal fallback.
  With `--all`, the current config's wait and the foreign wait run one after
  the other, so it waits up to 10 seconds for teardown. `mms daemon restart`
  no longer starts a replacement after such a stop. (#1238)

### Fixed

- `mms daemon stop` no longer takes a daemon that is already shutting down for
  a stale record. It decided "stale" from the listener, which a daemon closes
  before its teardown finishes, so it reported success mid-teardown and deleted
  the handshake a concurrent `stop` was waiting on. It now judges by the
  config's lifetime lock, which a daemon holds from before it publishes its
  handshake until after its teardown: a record is removed as stale only while
  that lock is free, and with `stop` holding it, so a starting daemon cannot
  publish in between; a held lock is waited on for up to 5 seconds, and
  `daemon stopped` is reported once it is released with the handshake gone.
  The same check runs with no handshake
  at all, for a daemon that has not published one yet. `stop --all` and
  `status` list a foreign daemon that has closed its listener but holds its
  lock, never signal it, and `--all` waits for its lock instead; `status`
  reports this config's daemon as `starting` or `unknown` when there is no
  handshake but the lock is held or cannot be checked, and adds `lock` to a
  `stale` one. **Behavior change**: `stop` exits 1 instead of 0 when this
  config's lock is still held, or cannot be checked, after the wait (for a
  held lock `restart` already exited 1, after its own wait, and now exits
  from the stop step); `stop --all` exits 1 for a foreign daemon whose lock is still
  held, including one whose listener closed after the listing, which it used
  to skip; foreign entries in `status --json` gain `listening` and `lock`, and
  one whose record cannot be read is listed, while its lock is held or cannot
  be checked, with `handshake_unreadable: true` and `null` `pid`, `host`,
  `port` and idle fields. (#1245)
- `mms daemon restart` no longer ends in a traceback when the lifetime lock
  file cannot be opened after the stop (an unwritable data dir, say). That
  probe now counts as "could not be checked": restart retries it within its
  5-second wait, starts a replacement only once the lock is free, and
  otherwise exits 1 with a message instead. (#1247)

### Docs

- README, getting-started and the Korean guide say to stop the daemon with
  the old build before an upgrade that changes the daemon protocol, and
  `docs/guides/operations.md` gains an Upgrading runbook. (#1243)
- The reference docs describe 0.7.0's structured delivery: the cache key's
  `delivery_format`, the one-time privacy sweep, strict LTM validation, and
  the `delivery_format` settings and stats line. (#1244)

## [0.7.0] — 2026-10-27

### Upgrade notes

- **Stop the old scoped daemon before upgrading, and restart every process
  that shares the pending SQLite files together.** The daemon protocol moves to
  v9. (#1232)
- **The response cache starts cold.** Cache keys now include the delivery
  format, so responses cached by 0.6.9 are not reused, and the first open
  re-checks every cached row for privacy. (#1232)
- **Selective TOCs change shape.** Markdown sections split differently and keep
  their heading lines; JSON entries report their real type. (#1232)
- **LTM responses are validated strictly.** An item of the wrong shape, `{}`,
  a missing `results` key or a whitespace-only reply is now a fault that counts
  against the circuit breaker instead of being partly used or treated as
  empty. (#1232)
- **An infinite TTL fails config validation.** (#1232)
- **Generated memory files and compact fallback IDs change format.** Existing
  files are not rewritten; feedback under old IDs does not carry over. (#1232)
- **The continuation tools advertise a new output schema,**
  `ContinuationOutput`, and a failed `select` no longer extends a key's TTL.
  (#1232)

### Added

- Opt-in `delivery_format="structured"` with server/tool overrides and optional
  `response_format` on continuation tools; legacy remains the default. Versioned
  JSON includes exact chunk keys, Unicode code-point offsets, JSON paths/types,
  Markdown source ranges and typed errors, including cross-format reads. (#1232)
- Serialized MCP-result budgets cover negotiated SDK additions and field
  filtering. Complete progressive/hybrid frames and progressing continuation
  capacity are checked before publication; storage/privacy failures use uncached
  safe fallback. Transient keys stay out of the response cache.
  Unicode token budgets share one density-derived cap across compression,
  initial structured frames and owned continuations. Inline TOC contents stay
  complete; tables that cannot fit fall back to progressive delivery. (#1232)
- Native upstream schemas, structured/non-text payloads and annotated text
  boundaries are preserved. Text twins are cleaned and capped separately;
  proxied errors carry STM JSON in text without replacing upstream output
  schemas. (#1232)
- Separate structured-wire accounting, progressive read measurements and matching
  auto-index metadata. Tuner retention ratios exclude serialized-envelope and
  native-bypass populations. Default legacy calls avoid unused wire projection
  and source classification; structured overrides cache derived metadata on
  demand. (#1232)
- Strict JSON and raw identity validation across storage, MCP and daemon formats,
  finite TTL validation, fence-aware headings and source-preserving selection
  metadata. SDK projection support is declared through the direct `mcp-types`
  dependency; incompatible projectors keep legacy service available and report a
  typed error for structured budgets that cannot be measured.
  Non-JSON logs, links and templates retain paragraph selection without claiming
  JSON paths or exact source ranges. (#1232)
- `mms list --json` reports each server's `delivery_format` and
  `tool_delivery_overrides`, with legacy delivery too. These are additive
  keys under the README's compatibility policy. (#1232)

### Changed

- Daemon protocol v9 keeps an old peer from rewriting chunk IDs. The pending
  store gains a nullable presentation-metadata column; rows written by 0.6.9
  stay readable. The heading index moves to a separate v3 key, so old and new
  builds do not rewrite each other's index. **Behavior change**: an old scoped
  daemon must be stopped before upgrading, and every process that shares a
  pending SQLite file must be restarted on 0.7.0 together, since instances
  sharing one file must run the same version. A 0.6.9 process can still read
  rows this release writes, but only as legacy delivery, without their
  presentation metadata. (#1232)
- The response-cache key now includes `delivery_format`, which is `"legacy"`
  by default. The cache privacy-policy epoch moves from 4 to 5, so the first
  open re-checks every cached row (credential scan plus removal of transient
  STM continuation keys), as on the upgrades to 0.6.7–0.6.9.
  **Behavior change**: no response cached by 0.6.9 is served after upgrading,
  so the first repeat of each call goes to the upstream again; while a
  0.3.0–0.6.9 build opens the same `proxy_cache.db`, each switch between
  builds repeats the privacy sweep. (#1232)
- Markdown heading detection ignores fenced code across compression, hints and
  indexes, drops closing `#` sequences, and accepts headings indented by up to
  three spaces. **Behavior change**: a `# comment` line inside a code fence no
  longer starts a section in the middle of the block, and a response whose only
  `#` lines are fenced is split into paragraphs as text; `## Title ##` is keyed
  `Title` (it was `Title ##`); a response whose only headings are indented by
  1–3 spaces is now Markdown (it was text). Every Markdown selection chunk
  keeps its heading line and trailing whitespace (it held the stripped body),
  and a heading with no body gets its own key, so TOC keys, sizes, previews
  and `select` output change for most Markdown responses. (#1232)
- JSON selective TOC entries report their type. **Behavior change**: scalar
  entries were all listed as `"string"` and are now `number`, `boolean` or
  `null`; an empty nested object, which used to be dropped, is listed under its
  own key. (#1232)
- LTM search and `context_compose` responses are validated before use. In
  0.6.9 an item whose content was missing or falsy (`null`, `""`, `0`,
  `false`) was dropped, a numeric-string score such as `"0.75"` was read as a
  number and any other string or NaN score as 0.0, and a non-object item or
  other non-string content (such as `5`) raised, which recorded an
  `error_other` fault on the direct path and, through the daemon, an
  `ltm_unavailable` fault. **Behavior change**: an item of the wrong shape
  (not an object; a non-string `content`, `source`, `namespace` or `chunk_id`; a
  non-numeric or non-finite score) now makes the whole response a
  `parse_error` with no hits, while an item with empty `content` or a
  `chunk_id` that is not UTF-8-encodable is still dropped on its own, as
  before; `{}` and a response without a `results` key, which were healthy
  empty results, are parse errors too, and a whitespace-only reply is an
  `empty_content` fault (`{"results": []}` is still healthy). Both record an
  `ltm_parse_empty` fault and a circuit-breaker failure, so an LTM server that
  answers `{}` now opens the breaker.
  `context_compose` items that used to be coerced (a non-string `source`
  passed through `str()`, a non-numeric or non-finite `score` set to 0.0) now
  fail the whole compose call. The hook's reader of daemon replies, which
  skipped malformed items, applies the same rule, and invalid raw chunk or
  correlation IDs on the daemon wire are refused. An invalid adjacent context
  ID drops only that neighbor. (#1232)
- TTL settings must be finite. **Behavior change**: `pending_ttl_seconds`,
  `ttl_seconds`, both `cache_ttl_seconds` fields and `default_ttl_seconds`
  accepted `inf` in 0.6.9 and now fail validation (NaN was already rejected).
  (#1232)
- Generated memory files put extracted tags in the frontmatter, so new files
  take part in Core's tag filtering. **Behavior change**: tags were a
  `tags: [...]` line at the end of the body; frontmatter string values are now
  JSON quoted (`source: "extracted/srv/tool"`), and titles, `extracted_from`,
  auto-index headers and agent intent escape line breaks, Unicode line
  separators, `` ` ``, `<` and `>` as `\uXXXX`. Fact bodies are not escaped.
  Existing files are not rewritten. (#1232)
- Compact fallback IDs, used only when Core returns no `chunk_id`, are a
  versioned digest of namespace, source and content. **Behavior change**: IDs
  change from the first 16 hex digits of the content's SHA-256 to
  `stm:compact:v2:…`; feedback and dedup history recorded under the old IDs is
  kept but does not carry over. (#1232)
- The continuation tools share one output model. **Behavior change**:
  `stm_proxy_read_more` and `stm_proxy_select_chunks` declare
  `ContinuationOutput` (it was one `<tool>Output` per tool) with an optional
  `stm` object beside `result`, and their descriptions changed. A selection
  key's TTL is renewed only when a selection succeeds; a failed `select` used
  to renew it too. (#1232)
- **The project status moves from alpha to beta.** The README banner and the
  PyPI classifier (`Development Status :: 4 - Beta`) now say beta, and a new
  Feature maturity section in the README names the beta core and lists the
  features that are still experimental, each with its reason. The
  compatibility policy is unchanged. (#1234)

## [0.6.9] — 2026-10-25

### Upgrade notes

- **The first start after upgrading takes longer when the response cache is
  large**
  ([GHSA-mf67-ghgq-cv54](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-mf67-ghgq-cv54)).
  The credential pattern set gained the PKCS#8 private-key rule, so the cache
  runs its one-time privacy sweep again, as it did on the upgrades to 0.6.7
  and 0.6.8. The sweep removes cached responses that carry a PKCS#8 key and
  keeps the rest. While a 0.3.0–0.6.8 build opens the same `proxy_cache.db`,
  each switch between the two builds repeats that sweep.

### Security

- **PKCS#8 private keys are now credentials to every privacy gate.** The PEM
  rule in `CREDENTIAL_PATTERNS` matched only algorithm-labelled headers such as
  `BEGIN RSA PRIVATE KEY`, so `-----BEGIN PRIVATE KEY-----` and
  `-----BEGIN ENCRYPTED PRIVATE KEY-----` passed every privacy gate. With a
  hosted LLM compressor or extractor configured, a response carrying one could
  be sent to it even with `privacy_scan_enabled` at its default; the response
  cache stored and replayed it; with auto-indexing or extraction on, it could be
  written to memory files; and selection telemetry kept a record whose metadata
  carried one. That is the form OpenSSL 3's `genrsa` and `genpkey` write by
  default, and the only PEM form an Ed25519 key has. The new rule also matches a
  header that a serializer folded across lines, as PyYAML does by default. It is
  byte-identical to memtomem's. **Behavior change**: see the upgrade notes above.
  Rotate any key that reached a hosted provider.
  ([GHSA-mf67-ghgq-cv54](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-mf67-ghgq-cv54))

## [0.6.8] — 2026-10-24

### Upgrade notes

- **The first start after upgrading takes longer when the response cache is
  large**
  ([GHSA-3v6c-9qpg-gf63](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-3v6c-9qpg-gf63)).
  The JWT rule's pattern text changed, so the cache runs its one-time privacy
  sweep again, as it did on the upgrade to 0.6.7 (measured then at about 16 ms
  per 32 KB cached row). The sweep removes nothing the old rule allowed. While
  a 0.3.0–0.6.7 build opens the same `proxy_cache.db`, each switch between the
  two builds repeats that sweep.

### Security

- **Crafted upstream text no longer stalls the proxy in the credential
  check.** The JWT rule in `CREDENTIAL_PATTERNS`, which the cache, the pending
  store, extraction and the LLM privacy scan run on responses and tool
  eligibility runs on tool metadata, could start a match after every `-` in a
  run of base64url characters and scan to the end of the run each time. 256 KB
  of `eyJ-` repeated held every proxied call for about 8 s. The rule now finds
  the same tokens in linear time and constant memory. Detection decisions are
  unchanged. Because the pattern text changed, the response cache runs its
  one-time privacy sweep on the first start after upgrading, and that sweep
  removes nothing the old rule allowed. **Behavior change**: see the upgrade
  notes above.
  ([GHSA-3v6c-9qpg-gf63](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-3v6c-9qpg-gf63))

## [0.6.7] — 2026-10-24

### Upgrade notes

- **The first start after upgrading takes longer when the response cache is
  large** (#1222, #1225). The cache runs its one-time privacy sweep again,
  as it did on the upgrade to 0.6.6, at about 16 ms per 32 KB cached row.
  While a 0.3.0–0.6.6 build opens the same `proxy_cache.db`, each switch
  between the two builds repeats that sweep.
- **`scorer_fallback` in the proxy metrics counts a call only for its own
  fallback** (#1219, #1223). With an embedding relevance scorer configured, new
  rows no longer pick up a concurrent call's fallback to BM25, and now record a
  SELECTIVE or HYBRID call's fallback through a scorer held from before a
  reload. Rows already recorded keep their values.

### Changed

- **The response cache opens without reading every cached body** (#1222, #1225).
  Each start used to scan the whole `proxy_cache.db` for rows carrying a
  transient retrieval key. It now checks only rows written or changed since
  the last start, which SQLite triggers already track. On a 99 MB cache a
  warm open dropped from about 0.4 s to 5 ms. The first start after upgrading
  runs the cache's one-time privacy sweep again, as 0.6.6 did (#1211); it
  scales with cache size, about 16 ms per 32 KB row. While a 0.3.0–0.6.6
  build opens the same cache, each switch between the two repeats that sweep.
  **Behavior change**: see the upgrade notes above.
- **EXTRACT_FIELDS fits a large JSON array to its budget in linear time**
  (#1220, #1224). It re-serialized the kept prefix for every item it tried, so
  on 1,500 items it serialized about 480 times the input; it now serializes
  under 3 times. An oversized scalar or string root is cut by binary search
  instead of a character-by-character scan. The output is byte-identical.
  **Behavior change**: none external.

### Fixed

- **The `scorer_fallback` metric records only the call's own fallback**
  (#1219, #1223). With an embedding relevance scorer configured, it was set by
  comparing a process-wide fallback count before and after the call, so a
  concurrent call's fallback to BM25 marked calls that did not fall back. A
  SELECTIVE or HYBRID call whose compressor still held the scorer from before
  a `relevance_scorer` reload was not marked when it fell back.
  **Behavior change**: see the upgrade notes above.

## [0.6.6] — 2026-10-22

### Upgrade notes

- **The response cache keeps fewer responses** (#1211, #1214). Its privacy
  check now also scans text with its JSON escapes decoded; the entry under
  Changed says what it rejects. On the first start after upgrading, the
  cache's one-time privacy sweep drops rows already cached that the new check
  rejects.
- **With `pending_store: "sqlite"`, some SELECTIVE, HYBRID and PROGRESSIVE
  responses are no longer written to `pending_selections.db`** (#1148,
  #1213); the entry under Changed says which. SELECTIVE and HYBRID return a
  boundary-aware truncation in their place and PROGRESSIVE the full cleaned
  response. The default `pending_store: "memory"` is unaffected.
- **JSON nested more than 512 levels deep is compressed as plain text**
  (#1212, #1215), and AUTO may route it to a different strategy. JSON nested
  near the interpreter's recursion limit (about a thousand levels, fewer on a
  deeper call stack) used to fail the call with `RecursionError`.
- **TRUNCATE's code-aware output can keep a different set of blocks**
  ([GHSA-7jqx-w58w-8h4p](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-7jqx-w58w-8h4p)).
  A code boundary preceded by blank lines now starts after them.

### Changed

- **The SQLite pending store no longer writes credential-bearing responses**
  (#1148, #1213). With `pending_store: "sqlite"`, a SELECTIVE, HYBRID or
  PROGRESSIVE response that matches STM's credential patterns is checked
  twice: as CLEAN hands it to compression, and as the row that would be
  written. A match in either
  means nothing is written to `pending_selections.db`. **Behavior change**: such a
  response now comes back as a boundary-aware truncation (SELECTIVE/HYBRID,
  `selective→truncate_on_sensitive` / `hybrid→truncate_on_sensitive`) or as
  the full cleaned response (PROGRESSIVE, `progressive→passthrough_on_sensitive`),
  uncached, with one INFO log line. Email addresses do not trigger it. The
  default `pending_store: "memory"` is unaffected; rows already in the file
  expire by TTL.
- **The response cache reads through JSON string escaping before its privacy
  check** (#1211, #1214). A credential whose label or quotes were JSON-escaped was
  cached: a `\u`-escaped label, or a JSON document carried inside a JSON
  string (`{"text": "{\"password\": …}"}`), which is common in tool results.
  The check now also scans the text with its JSON escapes decoded, up to three
  levels; text that still decodes further counts as sensitive. **Behavior
  change**: such responses are no longer cached, and on the first start after
  upgrading, the cache runs its one-time privacy sweep and drops rows already
  cached that the new check rejects. A false positive costs one uncached
  response.

### Fixed

- **A deeply nested JSON response no longer fails the tool call** (#1212, #1215).
  Valid JSON nested about a thousand levels deep made AUTO, EXTRACT_FIELDS,
  SCHEMA_PRUNING and SELECTIVE (and TRUNCATE and SKELETON, for an object)
  raise `RecursionError` out of the call, so the client got an error in place
  of the upstream's successful response; far deeper input broke HYBRID too.
  Compression now treats JSON nested more than 512 levels deep as plain text.
  **Behavior change**: a response nested 513 or more levels deep is
  compressed as text, not structurally, and AUTO may route it to a different
  strategy.

### Security

- **Crafted upstream text no longer stalls the proxy in CLEAN and COMPRESS.**
  Several scans of a tool response re-read the same text from every candidate
  start whenever a match failed, at quadratic cost or worse, on the event
  loop. A 31 KB response of repeated `- [](http://` held every proxied call
  for about 150 s under the default AUTO strategy, and 31 KB of unclosed
  `<a ` tags stalled CLEAN for about 3 s. The affected scans are the HTML,
  `<script>`/`<style>` and generic-type stripping and the link-flood check in
  CLEAN; the link and list-item counts in TRUNCATE's truncation note and its
  code-boundary search; content-type detection for PROGRESSIVE; and the
  heuristic fact extractor. All now run in linear time and find the same
  matches as before. **Behavior change**: a code boundary preceded by blank
  lines now starts after them. The blank lines stay with the block before it,
  where they are trimmed, so TRUNCATE's code-aware output can keep a different
  set of blocks, and a block's signature snippet is no longer empty when three
  or more blank lines precede it.
  ([GHSA-7jqx-w58w-8h4p](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-7jqx-w58w-8h4p))
- **Crafted upstream text no longer stalls the proxy while HYBRID, SELECTIVE
  or TRUNCATE fit it to the budget.** Fitting HYBRID's table of contents
  re-serialized the whole TOC for every candidate preview and every dropped
  entry. SELECTIVE numbered repeated headings by probing from `#2` upward each
  time. TRUNCATE's repeated-line path built its tail by inserting at the front
  of a list. All three cost time quadratic in the response, on the event loop.
  8,000 headings (86 KB) under the default AUTO strategy held every proxied
  call for over half a minute. Each step now runs in linear time and returns
  exactly what it did before.
  ([GHSA-37r7-mcmj-h6c2](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-37r7-mcmj-h6c2))

## [0.6.5] — 2026-10-20

### Upgrade notes

- **An upstream tool named outside the MCP tool-name grammar is no longer
  proxied** (#1090, #1191). A name holding a character outside
  `[A-Za-z0-9._-]` (a space, for one) was advertised with only the MCP SDK's
  warning, as long as the name the client composes
  (`mcp__<server>__<prefix>__<tool>`) fit the 64-character budget STM
  already enforced; such a tool now disappears from the client's tool list.
  Look for `nonconforming_tools` in `mms health --json` or a doctor WARN on
  that upstream.
- **STM's logs say less by default** (#1086, #1203, #1205). Below
  `WARNING`, only records from `memtomem_stm` loggers are written, so
  `httpx2`'s request lines and the MCP SDK's INFO/DEBUG lines are gone, and a
  logged traceback shows `[message withheld]` in place of each exception's
  text. `MEMTOMEM_STM_LOG_DEPENDENCIES=true` and
  `MEMTOMEM_STM_LOG_EXCEPTION_TEXT=true` restore them in the server's and the
  daemon's logs.
- **`stm_compression_feedback` refuses a report for a tool this proxy does
  not serve** (#1192, #1194). `server` and `tool` must be the upstream names
  (not the `prefix__tool` name the client sees). Reports already stored are
  kept; `stm_compression_stats` counts a stored tool name outside the MCP
  tool-name grammar under `(unrecognized)` and shows a nonconforming `tool`
  filter as `(unrecognized)`.
- **The hook no longer spawns or falls back on a `busy` or `expired` daemon
  reply** (#1198, #1201). That call gets no surfacing; with
  `hook.fallback = "cold"` it no longer runs the search in-process.
- **The daemon keeps at most 64 connections waiting for their first frame**
  (#1150, #1199). A new one closes the oldest of them, with no reply.
- **Some displayed values change** (#1090, #1091, #1190, #1191, #1195,
  #1196, #1206, #1207). An unknown Core `score_scale` reads `unrecognized`,
  the reranker model ID reads `reranker reported`, stored surfacing decisions
  and ratings STM never writes count under `other`, provider-chosen values
  leave error summaries, and `mms daemon status` labels a daemon under another
  config by its idle timeout instead of calling every one of them orphaned.
  Stored data is unchanged.

### Fixed

- **Error summaries no longer pass provider-chosen values through** (#1206,
  #1207).
  The fixed vocabulary that client-facing, health and metrics surfaces use
  for an exception quoted an OpenAI-compatible embedding provider's
  `data[].index` values and a non-finite vector component in its shape
  errors, named any `context_compose` schema number the core advertised, and
  showed any integer an `HTTPStatusError` reported as its status.
  **Behavior change**: those shape errors now read `'data[].index' is not a
  permutation of 0..N`, `'<field>[i]' is not a finite number` and
  `(schema above 4)` for a schema STM does not speak, and an HTTP status
  outside 100–599 leaves only the exception's type name.
- **Logged tracebacks no longer repeat exception messages** (#1086,
  #1205).
  A site that logged an exception with its traceback printed the exception's
  text on the traceback's last line, and an upstream, the LTM server, an LLM
  provider or the MCP SDK writes that text: an httpx `HTTPStatusError`, for
  one, quotes the request URL with its query string. **Behavior change**: in
  every handler STM installs, a traceback keeps its frames and each
  exception's class, and the message becomes `[message withheld]`, with an
  HTTP status, a reserved JSON-RPC code or a SQLite result-code name beside it
  when there is one. Notes, a `SyntaxError`'s source text and the column
  carets are left out, as is local detail such as an `OSError`'s path. Set
  `MEMTOMEM_STM_LOG_EXCEPTION_TEXT=true` for the full text in the server's and
  the daemon's logs; the hook and the configuration-failure stderr line always
  withhold.
- **Dependency INFO/DEBUG log lines no longer reach STM's logs** (#1086,
  #1203).
  At `MEMTOMEM_STM_LOG_LEVEL=INFO`, `httpx2` logged every upstream request with
  its full URL, so a `?token=` in an upstream `url` reached stderr and the log
  file once per request, and the MCP SDK logged the session id; at `DEBUG`,
  `httpcore2` added response headers and the SDK whole MCP messages.
  **Behavior change**: below `WARNING`, the server's, the daemon's and the
  hook's handlers pass only records from loggers under `memtomem_stm`. Set
  `MEMTOMEM_STM_LOG_DEPENDENCIES=true` to get the dependency lines back in the
  server's and the daemon's logs; the hook and the stderr line printed when
  the configuration itself fails to load always filter them.
  Records at `WARNING` and above are unchanged. `python -m memtomem_stm.server`
  now logs under `memtomem_stm.server` instead of `__main__`.
- **Surfacing stats show only the decisions and ratings STM records** (#1091,
  #1190).
  `mms stats`, the `feedback_summary` of `mms health --json` / `mms doctor
  --json`, and `stm_surfacing_stats` used to print every stored gate decision
  and rating as found. A feedback DB that cannot be opened read-only is now
  reported to the holdout-trial extractor by error type, without SQLite's
  message. **Behavior change**: in those maps, a stored value that is neither
  one of STM's fixed decisions and ratings nor `error:` followed by an ASCII
  identifier is counted under a new `other` key instead of under its own text.
  Totals are unchanged.
- **Upstream tool names and Core score-scale labels are checked before they
  are shown** (#1090, #1191).
  An upstream's tool names reached log lines, MCP responses, LTM frontmatter,
  telemetry and the MCP SDK's own registration warning as listed. Core's
  `score_scale` label reached logs, `stm_surfacing_stats` and the surfacing
  webhook as sent, and its `reranker` model ID a WARNING and
  `stm_surfacing_stats`. **Behavior change**: a tool whose name falls
  outside the MCP tool-name grammar (`[A-Za-z0-9._-]`, 1–128 characters) is
  no longer proxied. It is counted, never named: in a WARNING each time the
  upstream connects or re-lists its tools, in
  `stm_proxy_health` (still part of "N tools discovered", plus a line giving
  the count), as `nonconforming_tools` in `mms health --json` and `mms doctor
  --json`, and as a doctor WARN for that upstream. **Behavior change**: a
  `score_scale` STM does not know is shown as `unrecognized`, both in the
  webhook payload and in the `stm_surfacing_stats` "Score scale" and "Score
  scales" lines. A literal `unknown` from Core is counted there too, no
  longer merged with events Core did not label. The reranker model ID is
  shown only as `reranker reported`. Stored values are unchanged.
- **`mms daemon status` no longer calls every daemon under another config
  orphaned** (#1195, #1196).
  It listed each live daemon under a different config fingerprint as
  "orphaned by a config/protocol change" and said to stop them with `mms daemon
  stop --all`. When the MCP-launched server and the shell or hook have
  different `MEMTOMEM_STM_*` environments, those can be the daemons of running
  STM processes, which may start replacements on their next eligible request.
  A daemon now records in its handshake when it exits on its own
  (`idle_shutdown_seconds`: seconds, or `null` when
  `daemon.idle_timeout_seconds` is `0` or `inf`).
  **Behavior change**: `status` labels each such daemon `exits after Ns idle`,
  `never exits when idle`, or `idle timeout unknown` (e.g. a daemon started
  by an earlier build), and gives the warning and the `stop --all` hint only when
  one of the last two is present — on Windows, where `stop --all` cannot signal
  by pid, the hint names Task Manager. `status --json` `foreign` entries gain
  `idle_shutdown_seconds` and `exits_when_idle`. `stop --all` is unchanged and
  still stops every daemon under another fingerprint.
- **Compression feedback is accepted only for a tool this proxy serves**
  (#1192, #1194).
  The compression feedback DB is user-wide, and `stm_compression_stats` showed
  the tool name of every stored report as the client sent it, so one session
  could put arbitrary text in front of another. **Behavior change**:
  `stm_compression_feedback` refuses a report unless `server` and `tool` name
  an upstream tool this server has registered (the upstream names, not the
  client-side `prefix__tool` name), and the refusal does not repeat the
  values. Reports already stored are kept; in `stm_compression_stats` a tool
  name outside the MCP tool-name grammar is counted under `(unrecognized)`,
  and a nonconforming `tool` filter is shown as `(unrecognized)` in the
  "filtered by" line.
- **Silent connections can no longer exhaust the surfacing daemon** (#1150,
  #1199).
  The daemon accepted any number of connections that had not sent their first
  frame, and the token is inside that frame. Under the 256-descriptor limit a
  launchd-started process gets on macOS, fewer than 250 such sockets ran it out
  of file descriptors: hook and proxy requests then failed as if the daemon were
  dead, and asyncio logged a traceback for every refused accept.
  **Behavior change**: at most 64 connections may be waiting for their first
  frame; a new one closes the oldest of them, with no reply. A burst of more
  than 64 connections opened at the same moment loses its excess the same way.
  Requests past `daemon.max_pending_requests` still get `busy`. The `ping`
  queue snapshot (`mms daemon status --json`) gains `pre_auth_evictions`.
- **The hook no longer treats a busy daemon as a missing one** (#1198, #1201).
  When the daemon turned a surfacing request away as `busy` (over
  `daemon.max_pending_requests`) or `expired` (out of deadline), `mms hook`
  handled it like an unreachable daemon: it asked for a spawn, and with
  `hook.fallback = "cold"` it ran the search again in-process, adding load
  while the daemon was already overloaded. **Behavior change**: those two
  replies now mean no surfacing for that call, with no spawn request and no
  cold fallback; compression of the tool output is unaffected. Other daemon
  errors and an unreachable daemon behave as before.

### Security

- deps: the lockfile moves `certifi` from 2026.2.25 to 2026.10.19 for
  GHSA-6q48-6c7w-9gw2 (bundled emSign root CAs whose intermediate CA keys were
  compromised). STM declares no `certifi` floor; it arrives through the HTTP
  client, so an environment that pins an older `certifi` must move it up
  itself (#1210).

## [0.6.4] — 2026-10-18

### Upgrade notes

- **The MCP SDK floor is now 2.2.0** (#1156). `mcp[cli]>=2.2.0,<3` addresses
  CVE-2026-59951 (unbounded StreamableHTTP session accumulation). An
  environment pinned to `mcp` 2.0 or 2.1 must move up with this release.
- **Bad input ends with a report, not a traceback** (#1144, #1164, #1169,
  #1174, #1178, #1180, #1182, #1184, #1186, #1187). Input the readers did not
  anticipate (non-UTF-8 `~/.mms` state and host files, JSON nested too deeply
  or holding an over-long integer, a malformed policy bundle, a metrics file
  that is not a database, an unwritable config or state directory, a bad
  selection dataset) used to crash the `mms` command that read it. Malformed
  and non-UTF-8 proxy configs were already reported cleanly. What replaces
  the traceback depends on the command:
  - most print one `Error:` line and exit 1; under `--json`, the config
    commands (`add`, `remove`, `status`, `list`, `tune`, `gateway explain`,
    `project route`, …) and the `mms host` / `mms project` state commands
    print the `{"action", "ok": false, "error", "message"}` failure document;
  - `mms doctor` and `mms config validate` print their normal report with a
    failing check and exit 1, in text and `--json` alike;
  - `mms gateway status` reports such a bundle as `INVALID` (`"valid": false`
    under `--json`) and exits 0, as it already did for other rejected bundles;
    these shapes crashed with exit 1;
  - `mms eject` lists a non-UTF-8 target under `could not eject` and exits 1;
  - `mms daemon status` exits 0 and reports a non-UTF-8 handshake of its own
    config as `stale` with `handshake_unreadable`;
  - `mms selection replay` prints its `Error:` line on stderr only, leaving
    stdout empty under `--json`. It now also exits 1 on a broken `--config`
    or an invalid `MEMTOMEM_STM_PROXY` / `MEMTOMEM_STM_PROXY__*` override,
    where it used to exit 0 with a report anyway, on defaults for a broken
    file or with the override ignored (repair or unset the override), and
    rejects a non-string `dataset_id` that it used
    to copy into the report;
  - `mms host status` / `scan` exit 1 on unreadable state;
  - import discovery skips an undecodable Codex config and `mms hook install`
    ignores an undecodable `pyproject.toml`, and both keep running.
- **`--json` failures print a document** (#1140, #1175). `add`, `remove`,
  `prune`, `eject`, `status`, `list`, `health`, `gateway status` /
  `explain`, `tune` and `project route` used to leave stdout empty on many
  failures; they now print `{"action", "ok": false, "error", "message"}`.
  A script that read an empty stdout as the failure signal should branch on
  `ok` / `error`; exit codes are unchanged. `tune --json` with no
  metrics database prints its note on stderr instead of stdout.
- **Projects index checks are stricter** (#1156, #1161, #1162). A directory
  or other non-regular `~/.mms/projects.toml` is an error instead of an empty
  index. `mms project enable` / `disable` read the index before they change
  the project's settings, so a read failure changes nothing; if the index
  write after the marker save fails, they exit 1 and say what was saved and
  that a rerun completes it. `mms project list --prune` also removes
  registrations whose marker is missing, and aborts without changing the
  index on an inaccessible or invalid project.
- **Control and bidi characters in displayed values print as `\uXXXX`**
  (#1167, #1172, #1177). This covers config key names, operator-supplied
  paths, ids and filters, and logged tracebacks (a newline injected into a
  traceback's location still splits it across lines); `--json` documents
  keep the raw text. Ordinary values are unchanged. The server's early-failure
  traceback is plain `LEVEL name: message` text instead of Rich's panel, and
  is printed once.
- **Progressive entries honor their stored TTL** (#1157). Expired or malformed
  entries cannot be renewed, and `ttl_seconds: 0` now expires immediately:
  the first chunk is delivered with an expiry notice. Upgrade all processes
  that share one SQLite pending-store file together.
- **The email rule matches more, and the cache repairs itself once** (#1149).
  Text with an address such as `--@example.com` or `jöe@bar.com` now counts as
  sensitive in every check that uses the default patterns: the response is
  not cached or indexed, extracted facts from it are not stored, and a
  surfacing query holding one is digested before the LTM search.
  `mms selection replay` refuses a `--dataset` that contains such an address
  (`dataset matched sensitive-content patterns`, exit 1), where 0.6.3 ran it;
  remove the address from the dataset. The first start after upgrading runs
  the response cache's one-time privacy repair sweep, which takes time
  proportional to the cache's size.
- **Gateway errors and the webhook query hide values** (#1141). `mms gateway
  status` / `explain` print each config error's location and type. The
  surface webhook's `query` now equals the persisted `surfacing_events.query`:
  with `persist_query_text: false` it is a `sha256:` digest instead of the raw
  query, and a sensitive query's digest differs from the one 0.6.3 sent. With
  the default `true`, the payload changes only for a query that the broader
  email rule below now classes as sensitive, which arrives as a digest.
- **Smaller default-path changes.** Truncated sections keep duplicate lines
  and closing fences, and metadata-bypass calls count toward the session's
  token totals instead of adding 0, which can move the savings percentage
  (#1142). The auto-tune readiness labels count only `rrf`
  and unscaled feedback, as the tuner does (#1142). A dict or list under a
  semantic key such as `query` no longer feeds the surfacing query (#1143).

### Changed

- progressive: use a bounded, compressed heading index for sequential and interleaved
  chunk reads; store it separately from TTL metadata so expiry cleanup stays cheap.
  Persist indexes across SQLite restart and repair legacy entries on first valid
  read. Responses exceeding the index limits retain suffix scanning (#1153, #1158).

- server: `stm_selection_stats` parses the selection log in a worker thread instead
  of on the event loop (#1152, #1168). Near the 50 MB rotation cap one call stalled
  in-flight proxied calls for about 0.24 s; measured max loop lag drops to about
  18 ms. The worker holds the log's rotation lock while it reads, so this process's
  writer defers a rotation instead of renaming the file under it. On Windows that
  rename would fail, and the append that triggered it would be lost. If the lock
  cannot be taken, because another reader holds it or it cannot be created, the
  read runs on the loop as before.
  `stm_tuning_recommendations` stays on the loop: it measured under 1 ms on real
  data at the default metrics retention (`max_history` 10,000).
  **Behavior change**: none external.

- performance: `mms` no longer imports the `~/.mms` state layer (and with
  it `pydantic` and `tomli_w`) to start the CLI group; the daemon adapter
  computes its config fingerprint once instead of per request;
  `stm_tuning_recommendations` reads tool profiles once instead of twice.
  The surfacing query extractor no longer stringifies a dict or list passed
  under a semantic key such as `query` or `path`. **Behavior change**: such
  a container value no longer contributes to the surfacing query; strings
  and numbers still do (#1143).

### Fixed

- cli: `mms selection replay --dataset` reports a dataset whose evaluator fields are invalid
  instead of crashing (#1185, #1187). The loader checked what it needs for split accounting but
  not every field the evaluator reads later, so four inputs passed it and then ended in a
  traceback: a case `profile` that is not an exposure profile (`ValueError`), a candidate
  with no `name` (`KeyError`), a `tool_expose_in_profiles` or `server_expose_in_profiles`
  signal that is not a list of profiles (pydantic `ValidationError`), and, on Python 3.12
  with `--json`, a deeply nested `dataset_id` (`RecursionError` while writing the report).
  The loader now parses the profile and builds both exposure models the way the evaluator
  does, and requires `name` and a string `dataset_id`. Each failure is one `Error:` line that
  quotes no value. A case field error names the case; a candidate field error names the
  case and the candidate.
  An absent profile, or an absent or `null` exposure signal, still means the default.
  **Behavior change**: a non-string `dataset_id` (number, `null`, list, object), which
  used to be copied into the report, is now rejected. The other inputs used to end in a
  traceback (exit 1) and now exit 1 with the error line.

- cli: `mms selection replay --dataset` reports a dataset with an integer past the
  interpreter's digit limit, nested too deeply to parse, or holding a non-finite number,
  instead of crashing (#1183, #1186).
  The dataset loader caught `JSONDecodeError` (and, from #1169 below, `UnicodeDecodeError`)
  but not the plain `ValueError` or the `RecursionError` that `json.loads` raises for the
  first two.
  Both now exit with `Error: invalid dataset JSON: a value could not be parsed (ValueError)`
  or `… nested too deeply to parse (RecursionError)`, in text and `--json` mode alike;
  the conversion's own text is not quoted. A dataset that parses but carries `NaN`,
  `Infinity` or an overflowing literal such as `1e999` in a field the loader does not
  check failed the same way, with a `ValueError` from the canonical serialization that
  computes the dataset hash; it now exits with `Error: dataset contains a non-finite
  number (NaN or Infinity)`.
  **Behavior change**: these inputs used to end in a traceback (exit 1); the command
  now exits 1 with its normal error line.

- cli: an OS failure writing a `~/.mms` state file exits cleanly instead of with a
  traceback (#1181, #1184). `registry.toml`, `projects.toml`, `import_state.toml` and a
  project's `.mms/project.toml` are written by four savers that let the `OSError` from
  the atomic write escape, so a read-only directory or a full disk ended `mms project
  init`, `mms project list --prune`, `mms import --apply` and `mms host sync --apply`
  in an uncaught `PermissionError`. The savers now raise a state error that every
  `mms project` / `mms host` / `mms import` command already renders: `Error: cannot
  write <file> (PermissionError); the file was not replaced by this write`, and in
  `--json` mode (`project list`, `host sync`) the failure document with code
  `mms_state_write_failed`. When the failing write is the second of two (`project
  init`'s index after its marker, `import` / `host sync`'s sidecar after the
  registry), the message adds `; already written: <first file>`. `mms project enable`
  / `disable` keep their own partial-completion messages (#1161).
  **Behavior change**: these failures exit 1 with one error line (and one `--json`
  document where the command has `--json`) instead of a traceback; exit codes are
  unchanged.

- cli: `mms config validate`, `mms doctor` and the `.mcp.json` merge behind
  `mms init --client json` report a JSON file holding an integer literal past the
  interpreter's digit limit (4,300 digits by default) instead of crashing (#1179, #1182).
  `json.loads` raises a plain `ValueError` for it, not a `JSONDecodeError`, and those
  readers caught only the latter; the `.mcp.json` merge also let a `RecursionError`
  from deep nesting through. `config validate` and `doctor` now report `invalid JSON:
  a value could not be parsed (ValueError)` (as an error and as a failing `config
  JSON` check), and the merge aborts with `Failed to parse <path>: ValueError.` (or
  `RecursionError.`) and leaves the file untouched. The conversion's own text is not
  quoted.
  **Behavior change**: these inputs used to end in a traceback (exit 1); the commands
  now exit 1 with their normal report.

- cli: an OS failure on the proxy-config write path exits cleanly instead of with a
  traceback (#1176, #1180). Every `stm_proxy.json` mutator (`add`, `init`, `remove`,
  `surfacing`, `prune`, `eject`, `gateway mode`, `tune --apply`, `project route --apply`)
  shares two steps that can raise after the command decided to write -- opening the
  write lock and the atomic replace -- and `tune --apply` / `project route --apply` add a
  third, the pre-apply backup snapshot. A read-only
  config directory or a lock path that cannot be opened ended each of them in an
  uncaught `PermissionError` / `IsADirectoryError` with an empty stdout. The decorator
  that already renders the lock timeout now renders these too: text mode prints
  `Error: cannot write <config> (PermissionError); the file was not replaced by this write` (or
  `cannot create a backup of …`, or `cannot open the write lock <lock> (…)`), and the
  commands with a `--json` envelope emit `config_write_failed` (with `path`) or
  `config_lock_unavailable`. The `~/.mms` lock has the same guard, rendered as
  `mms_lock_unavailable` by the state-error decorator on `mms project` / `mms host` /
  `mms import`. The "not replaced by this write" claim rests on the write helper: the
  backup runs before the replace, and the replace renames a finished sibling temp file,
  so an `OSError` out of either step leaves the file as it was. It is a claim about the
  failing write only: a command that saves twice (`add --from-clients --prune`) may
  already have landed its first save.
  **Behavior change**: these failures exit 1 with one error line (and one `--json`
  document where the command has an envelope) instead of a traceback; exit codes are
  unchanged.

- cli: `mms tune`, `mms gateway status` / `explain` and the `~/.mms` TOML readers
  report a corrupt or malformed input instead of crashing (#1176, #1178). A metrics or
  feedback SQLite file that is not a database made `tune` exit with a traceback;
  it now exits 1 with `cannot open the metrics store (<path>): DatabaseError`
  (or `the feedback store`) and, with `--json`, a `store_invalid` document. A policy bundle whose tool
  `decision` is a list, an integer literal past the interpreter's digit limit,
  or nesting past its recursion limit escaped the bundle parser as `TypeError`,
  `ValueError` or `RecursionError`; each is now a bundle error, so `gateway
  status` prints `INVALID` and `gateway explain` the `bundle_invalid` document.
  A `registry.toml` / `projects.toml` nested past the recursion limit, holding
  an integer literal past the digit limit, or declaring a `schema_version` too
  large to print, escaped `project route` and the other `~/.mms` readers as a
  traceback; all three are now the `mms_state_invalid` failure every other
  corrupt state file already produces. The remaining #1176 items
  (an unwritable config directory or an unopenable write lock under `project
  route --apply` and the other config mutators) are fixed by #1180 above.
  **Behavior change**: these inputs used to end in a traceback with an empty
  stdout; they now exit 1 with one error line and, in `--json` mode, one
  failure document (`tune` adds the `store_invalid` code). `gateway status`
  keeps its exit 0 with `INVALID` for a rejected bundle, so the three bundle
  shapes move from exit 1 to exit 0.

- logging: a traceback attached to a log line is escaped the way the line's own
  values are (#1173, #1177). #1166 escaped the env-hint lines that name a broken
  `MEMTOMEM_STM_*` variable, but the `ValidationError` traceback attached by
  `log_stm_config_failure` and by server startup still rendered the failing
  location raw, and that location quotes the operator's upstream key from
  `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<KEY>__…`, so a bidi control or an
  escape sequence in the name reached stderr and the log file. Every handler STM
  installs (server stderr and `MEMTOMEM_STM_LOG_FILE`, the daemon's stderr and
  `stm-daemon.log`, the early-failure stderr handlers) now formats exception and
  stack text through `DisplayEscapingFormatter`, line by line, so the stack keeps
  its shape while C0/C1 controls, bidi controls and lone surrogates become
  `\uXXXX`. `mms hook` installs the same formatter on a bare-message stderr
  handler, the destination and shape of the stdlib's last-resort handler it used
  before, so the pass-through barrier's traceback is covered too. Left open by
  design: a newline the operator injected still splits a location across two
  lines inside the traceback, and under the hook's bare-message format that second
  line is not distinguishable from a message of its own; what is closed is
  reordering (bidi controls) and terminal control sequences.
  Server startup's own early-failure line (`Invalid MEMTOMEM_STM_* environment
  configuration`) used to render through the MCP SDK's Rich handler, which the
  server module installs at import and which a plain `basicConfig` could not
  replace; the server now takes the root logger over there as it already did on
  the success path.
  **Behavior change**: logged tracebacks render such characters as `\uXXXX`
  instead of raw; ordinary tracebacks are byte-identical. The server's
  early-failure traceback is plain text in the `LEVEL name: message` stderr format
  instead of Rich's panel. `memtomem-stm` and every `mms daemon` subcommand
  still exit 1 on an invalid `MEMTOMEM_STM_*` environment, but no longer let the
  interpreter print the same traceback a second time after the logged one.

- cli: `mms tune --json`, `mms gateway status --json`, `mms gateway explain --json` and
  `mms project route --json` emit the `{"action", "ok": false, "error", "message"}`
  failure document on every remaining operational failure, instead of a stderr line
  with an empty stdout (#1138, #1175). `tune` reports `config_not_found`, and its typed
  validation with the environment overlay now keeps the loader's failure category:
  `config_unreadable` for an I/O failure, `config_invalid` otherwise, with the
  location-and-type summary in `message`. `gateway status` / `explain` report
  `config_invalid`; `explain` adds `source_not_bundle`, `profile_mismatch`,
  `bundle_unreadable`, `bundle_invalid` and `unknown_tool`. `project route` reports
  `project_not_initialized`, `project_not_found`, `project_ambiguous`,
  `project_missing` and `result_invalid`. `tune --json` with no metrics database
  yet emits the empty preview document and moves its "nothing to tune" note to
  stderr; it used to print that note on stdout. `project route`'s `result_invalid`
  document carries the location-and-type summary; the terminal keeps the detailed
  message. Text output is otherwise unchanged, except that a config `tune` cannot
  re-read, or that is gone by its typed load, is reported as unreadable or not found
  instead of as failing validation.
  **Behavior change**: in `--json` mode these failures now write a JSON document to
  stdout (exit code unchanged); a script that read an empty stdout as the failure
  signal should branch on `ok` / `error`. `tune --json` with no metrics database
  prints its note on stderr instead of stdout.
  `ConfigLoadResult` gains `error_kind` (`"unreadable"` / `"invalid"` / `None`).

- cli: `mms doctor` and `mms config validate` report a config file nested too deeply
  to parse instead of ending in a `RecursionError` traceback (#1139, #1174). Both parse the
  file themselves, outside the reader #1144 fixed; each now reports `invalid JSON:
  nested too deeply to parse (RecursionError)`, as a failing `config JSON` check in
  `doctor` and as an error in `config validate`, in text and `--json` output. The
  reader that completes environment-only upstream entries from the file during
  `STMConfig()` treats such a file as unreadable, like a malformed one.
  **Behavior change**: these inputs used to end in a traceback (exit 1); both
  commands now exit 1 with their normal report.

- cli: validate the projects index before `mms project enable/disable` writes the
  marker (#1145, #1161). **Behavior change**: index read failures leave project settings
  unchanged; if a later index write fails after the marker was saved, exit 1 with
  explicit partial-completion and rerun guidance instead of implying no change.

- cli: reject a non-regular projects index in the shared loader (#1160, #1162).
  **Behavior change**: a directory or other non-regular `~/.mms/projects.toml`
  now produces a clean exit 1 instead of being treated as an empty index;
  JSON-capable commands return `mms_state_invalid` with `--json`. `mms project init`
  fails before creating a marker or overwriting an existing marker with `--force`.
  A missing index remains supported. Non-UTF-8 index handling is the #1164 entry
  below.

- cli: report a non-UTF-8 `~/.mms` state file or project marker as a clean exit 1
  instead of a `UnicodeDecodeError` traceback (#1159, #1164). The shared TOML loader now
  raises the same corruption error as a TOML parse failure, naming the path and the
  byte offset but not the bytes; `--json` commands return `mms_state_invalid`.
  This covers every command that reads that state, including `mms import`, `mms host`
  and `mms project`. Two host-config readers had the same gap: a non-UTF-8 Codex
  `config.toml` is now skipped during import discovery like a malformed one, and
  `mms hook install`/`uninstall` refuse a non-UTF-8 host config with the same
  offset-only message and leave it untouched, also when the file turns non-UTF-8
  between plan and apply. Install-type detection skips a non-UTF-8
  `pyproject.toml` in the current directory or its parents, as it skips a malformed one.
  **Behavior change**: these inputs used to end in a traceback (exit 1). Now the
  `mms` state commands and `mms hook install`/`uninstall` print one
  `Error: <path> … not valid UTF-8 (byte offset N)` line and exit 1, and `--json`
  state commands also print the failure document. Import discovery skips an
  undecodable Codex config and `mms hook install` ignores an undecodable
  `pyproject.toml`; in both cases the command keeps running.

- cli, daemon: report unreadable and non-UTF-8 files that #1159 left out as clean
  errors instead of tracebacks (#1163, #1169).
  - `~/.mms/registry.toml`, `import_state.toml` and a project marker that cannot be
    read, or whose directory cannot be inspected, raise the same corruption error
    as the projects index: `<path>: cannot read (PermissionError)` or
    `cannot inspect (…)`. Project detection (`mms project show`, `route`) applies
    the same rule to the marker it finds walking up from the current directory.
    A missing file, or one under a non-directory parent, is handled as before: an
    empty registry or import state, `file not found` for a marker.
  - `mms eject` refuses a non-UTF-8 `.mcp.json` or Claude Desktop target with
    `<path> is not valid UTF-8 (byte offset N)`, leaves the file and the STM entry
    in place, and prints the manual restore hint. The Desktop pruning writer behind
    `mms add --from-clients --prune` refuses such a file the same way. A failure
    to inspect the target no longer escapes before the read either.
  - `mms daemon status` ignores a non-UTF-8 handshake file from another config, and
    reports one for its own config as `stale` with `handshake_unreadable`.
  - `mms selection replay --dataset` reports a dataset that cannot be decoded as
    `dataset is not valid <ENCODING> (byte offset N)`, naming the encoding the JSON
    parser detected (UTF-8, or UTF-16/32, which it also accepts).

  **Behavior change**: each of these inputs used to end in a traceback. The `mms`
  state commands and `mms selection replay` now print one `Error:` line and exit 1;
  `--json` state commands also print the `mms_state_invalid` failure document.
  `mms eject` lists the entry under `could not eject` and exits 1. `mms daemon status`
  exits 0. No message quotes file bytes.

- cli, proxy: escape config key names and implicated environment-variable names in
  the config validation errors listed below (#1147, #1167). A key carrying a newline or a
  bidi control, such as an upstream's name, could forge an extra terminal line or
  reorder the rest of it. Operator-supplied paths and arguments and the hook/daemon
  log line follow in the #1166 entry below. Now escaped:
  - the proxy config loader's warnings: `Failed to parse proxy config`,
    `Env-only proxy config failed validation`, the unknown-key list, and the
    implicated `MEMTOMEM_STM_PROXY__*` names;
  - the text output of `mms selection feedback` config errors, including the
    config path;
  - `mms gateway status` / `explain` on an invalid config;
  - the `mms health` Surfacing Bootstrap error, and its debug log line;
  - the variable hint in the runtime-policy errors of `mms hook install` and of
    registration.

  `--json` documents and `ConfigLoadResult` keep the raw text for their consumers.
  One exception: the setup commands' `--json` `message` (for example, `mms register
  --json`) is a copy of the last stderr line, so it carries the same escaping.
  The display escaping now lives in `memtomem_stm.utils.display`, so the loader can
  use it; `cli/_display` re-exports it.
  **Behavior change**: none for ordinary names and paths. A displayed value that
  contains a control or bidi character now prints as `\uXXXX`.

- cli, proxy: escape operator-supplied paths, ids, filters and exception text in
  terminal and log output (#1166, #1172). They are echoed into the same lines #1147 escaped
  key names in, and a newline or a bidi control in one could forge or reorder a line.
  Now escaped:
  - every `mms selection feedback` failure message, in text output: the log path,
    `--selection-id`, the `--server`/`--tool` filter, a selection id read back from
    the log, and exception text such as an unreadable segment or a lock error;
  - `mms selection replay`: the missing `--log` path, evaluation errors, and the
    dataset id in the text summary and `summary.md` (the `--json` report keeps it);
  - the config path in every proxy config loader log line: permissive mode,
    unknown keys, the `tool_annotation_policy` advisory, inert upstreams, `Failed to
    parse proxy config`, and the missing-file debug line;
  - the variable names in the hook/daemon `invalid MEMTOMEM_STM_* configuration
    while …` log line and in the server's startup `Invalid MEMTOMEM_STM_* environment
    configuration` log line.

  `--json` documents keep the raw values. The traceback that those two log
  lines attach, which rendered the failing validation location raw, is escaped
  by #1177 above.
  **Behavior change**: none for ordinary values. A displayed value that contains a
  control or bidi character now prints as `\uXXXX`.

- progressive: enforce each response's stored sliding TTL before renewal and
  during publication cleanup, using backend-local clocks and atomic expiry checks
  (#1155, #1157). **Behavior change**: expired or malformed progressive entries cannot
  be renewed; absent metadata or an invalid explicit TTL is a miss instead of a
  default lifetime.
  Configured `ttl_seconds: 0` now expires immediately: the initial chunk is
  delivered, with an expiry notice instead of a command when content remains. SELECTIVE
  retrieval rejects progressive keys, preventing cross-strategy TTL revival.
  Legacy metadata objects without TTL retain the 1,800-second default. Upgrade
  all processes sharing a SQLite pending-store file together.

- cli: project pruning and named lookup now share explicit path and marker
  validation. Missing-marker recovery preserves the indexed name and explains
  that re-init resets enabled MCPs. **Behavior change**: `mms project list
  --prune` also removes missing-marker registrations; inaccessible or invalid
  projects abort pruning without changing the index and identify the failed entry.
  Non-directory roots remain prunable without deleting files (#1154, #1156).

- compression: section-aware truncation in `TruncateCompressor` skipped
  every later line equal to one it had already kept, so a section lost its
  closing code fence (` ``` `) and any repeated line. It now resumes after
  the lines it kept, in document order. Metadata-bypass calls also add
  estimated token counts to the session's token totals instead of 0, and the
  ratio-guard fallback no longer re-runs hybrid compression
  when hybrid was the strategy that just failed. **Behavior change**:
  truncated sections keep duplicate lines and closing fences, and
  metadata-bypass calls now count toward the session's original and
  compressed token totals, which can move the reported savings percentage
  (#1142).
- surfacing: the "auto-tune ready" / "need N more" labels in
  `stm_surfacing_stats` counted feedback on every score scale, while the
  tuner only uses `rrf` (and unscaled) events. They now apply the same
  score-scale filter. A `cache_ttl_seconds` of 0 or less no longer stores
  entries in the surfacing cache (lookups already missed). **Behavior
  change**: the labels can show fewer rated events on stores with non-`rrf`
  feedback (#1142).
- privacy: the email rule in the sensitive-content detector slowed down
  quadratically on long unbroken runs containing dots: 64 KB of `a.a.a.…` took
  about 2 s. One such response could stall any scan that uses the default
  patterns, such as the response cache's privacy gate. The rule is now linear
  (256 KB in a few milliseconds). **Behavior change**: the rule also matches
  a local part with no word boundary in it (`--@example.com`) or one right
  after a non-ASCII letter (`jöe@bar.com`). Every check that uses the default
  patterns now treats such text as sensitive: it is not cached or indexed,
  facts extracted from it are not stored, and a surfacing query holding one
  is digested before the LTM search.
  The response cache's privacy fingerprint covers the pattern text, so the
  first start after upgrading runs the cache's one-time privacy repair sweep,
  which takes time proportional to the cache's size (#1149).
- cli: a hand-edited `~/.mms` state file (`registry.toml`, `projects.toml`,
  `import_state.toml`, a project marker) that fails to parse or validate no
  longer ends an `mms host`, `mms project` or `mms import` command in a
  traceback (#1144). Each prints `Error: <path>: <reason>` and exits 1; with
  `--json`, stdout carries the failure document with `mms_state_invalid`,
  `mms_schema_mismatch` or `mms_lock_timeout`. A schema failure names each
  location and error type, such as `servers.x.command (string_type)`, instead
  of the pydantic message, which could quote the rejected value. `mms project
  init` reads the projects index before it writes the marker, so an unreadable
  index no longer leaves a marker that the rerun refuses without `--force`.
  `mms selection replay` stops on a `--config` file that cannot be read or
  parsed, or on invalid `MEMTOMEM_STM_*` overrides, instead of evaluating on
  defaults. The proxy CLI's config reader rejects `"upstream_servers": null`
  and reports JSON nested too deeply to parse as a parse failure; both used to
  end in a traceback. Removing STM's entry from Claude Desktop's config keeps
  the file's existing permissions; it used to narrow `0o644` to `0o600`.
  **Behavior change**: `mms host status` and `mms host scan` exit 1 when the
  state files cannot be read; they used to crash. `--json` runs of these
  commands write a failure document where stdout was empty. `mms selection
  replay` with a broken `--config` exits 1 where it used to exit 0 with a
  report computed on defaults.
- cli: a `--json` run whose config file could not be read or parsed wrote
  nothing to stdout, even though `--json` promises one JSON document for
  operational failures. The human error went to stderr and the exit code was
  1. This affected `add`, `remove`, `prune`, `eject`, `status`, `list`,
  `health`, `gateway status`, `gateway explain`, `tune` and `project route`.
  These commands now also print `{"action": ..., "ok": false, "error":
  "config_unreadable" | "config_invalid", "message": ..., "path": ...}` with
  exit 1. `config_unreadable` means the file cannot be read.
  `config_invalid` means it is not UTF-8, not JSON (including JSON nested too
  deeply to parse), not an object, or has an `upstream_servers` that is not an
  object; the deep-nesting and `null` cases are #1144 above. The message is
  the same sentence as the stderr line, which names the path and the error
  type, never the file's content.
  `remove`, `prune` and `eject` read the config before they check `--yes`, so
  a broken file gets the document rather than `confirmation_required`; they
  exited 1 on such a file on 0.6.3 as well. The other `--json` failures that still
  print no document (`tune`'s missing file and failed validation, and the
  `gateway` and `project route` command errors) were #1138, fixed by #1175
  above (#1099, #1140).
- surfacing: when the LTM server was configured with
  `ltm_mcp_transport = "streamable_http"` and could not be reached, the
  failure was reported as `RuntimeError` ("LTM adapter owner task stopped")
  instead of the transport error. The logs read `LTM warm-up failed …:
  RuntimeError` and `surfacing disabled: RuntimeError`, and the real error
  appeared only in a DEBUG traceback. As in #1132, a task group inside the SDK
  transport cancels the task that owns the connection when a request fails.
  The adapter's start and reconnect now raise the error recovered while
  rolling back, so those lines name the transport failure. The
  `owner task exited unexpectedly` WARNING stays, because a cancellation from
  outside whose rollback also fails looks the same, but it now names the
  failed start. Surfacing was already disabled in either case; only what is
  reported changes (#1136, #1137).

### Security

- security: require MCP SDK 2.2.0 or newer to address CVE-2026-59951
  (unbounded StreamableHTTP session accumulation), and refresh the lockfile (#1156).

- cli: `mms gateway status` printed the first validation message for an
  invalid config, and `mms gateway explain` printed the whole pydantic error.
  Both can quote the rejected values. They now print each error's location
  and type, like the other CLI config reads. **Behavior change**: the error
  reads `invalid proxy config: upstream_servers.x (value_error)` instead of,
  for example, `Value error, reconnect_delay_seconds (7777.0) must be <=
  max_reconnect_delay_seconds (5.0)` (#1141).
- surfacing: the surface webhook payload's `query` ignored
  `persist_query_text`. It carried the raw extracted query, or, for a query
  matching a sensitive pattern, the `sha256:` digest that retrieval already
  used. It now carries the same value as the persisted
  `surfacing_events.query`. **Behavior change**: with `persist_query_text:
  false`, subscribers receive a `sha256:` digest instead of the raw query,
  and a sensitive query's digest becomes the persisted one (a digest of the
  retrieval digest), which differs from what 0.6.3 sent. With the default
  `true` this change leaves the payload as 0.6.3 sent it; a query that the
  #1149 email rule now classes as sensitive arrives as a digest there too
  (#1141).

## [0.6.3] — 2026-10-12

### Upgrade notes

- **An unreachable HTTP upstream no longer keeps the server from starting**
  (#1132, #1134). On 0.6.2, one `streamable_http` upstream that could not be
  reached at startup made the whole STM server fail to start. It is now
  recorded as failed in `stm_proxy_health` and the other upstreams start.
  No configuration change is needed; this is the reason for the release.
- **Annotated multi-block responses are cleaned again** (#1121, #1130). A
  successful response with two or more text blocks, any of them carrying
  `annotations` or block `_meta`, still keeps its block boundaries and skips
  compression, but each block now goes through the tool's `cleaning` settings
  before the budget cap, as all of its text did on 0.6.1 before 0.6.2 kept
  the blocks apart. On the default config, two annotated blocks of 46,803
  chars of HTML around a three-letter word each deliver the two words, where
  0.6.2 delivered 16,000 chars of markup and truncation notice and 0.6.1 the
  two words merged into one string. To receive the raw text as 0.6.2 did,
  set `cleaning.enabled: false` for the tool; `strip_html: false` keeps the
  markup and still applies the rest of cleaning.
- **Late replies during shutdown are refused** (#1124). A tool call whose
  upstream reply arrives after the proxy manager stopped now fails with
  `ManagerStoppingError`. On 0.6.2 such a reply raised a bare `KeyError`,
  except an upstream error reply or a reply with no text block (empty,
  image-only, structured-only), which reached the client.
  Calls that finish before shutdown are unchanged.
- **Follow-up reads answer "not found" after shutdown** (#1129).
  `stm_proxy_read_more` and `stm_proxy_select_chunks` no longer reopen the
  SQLite pending store between `stop()` and the next `start()`; they answer
  "not found or expired" and "Selective compression not active".
- **`mms stats` stops warning about annotated bypass rows** (#1126). Those rows
  are now labelled `none→metadata_bypass`, and tuner profiles and the
  readiness count in `mms status` / `mms doctor` leave them out. Rows written
  by 0.6.2 keep no label and still count until newer rows replace them.

### Changed

- proxy: a response whose annotated text blocks are kept apart instead of
  compressed (#1112, #1118) delivered each block's raw text, so markup used up
  the tool's budget. On the default config, two annotated blocks of 46,803
  chars, each a three-letter word wrapped in HTML tags, delivered 16,000
  chars: markup from the first block, an empty second block and the
  truncation notice. They now deliver the two words, 6 chars.
  Each block is now cleaned on its own with the tool's `cleaning` settings
  before the budget cap, keeping its `annotations` and `_meta`; a block that
  cleans to nothing is delivered empty. A paragraph repeated in another block
  is kept, since that block may address a different audience, and
  `max_upstream_chars` still bounds the raw text before cleaning. The
  `proxy_metrics` row now records the cleaned length and cleaning time.
  **Behavior change**: these responses arrive cleaned, so their text can be
  shorter than before and more of a long response fits the budget; a tool
  with `cleaning.enabled: false` delivers the same text as before (#1121,
  #1130).

### Fixed

- proxy: when a `streamable_http` upstream could not be reached while the proxy
  started (a closed port, for one), `ProxyManager.start()` raised
  `CancelledError`, so the whole STM server failed to start and every other
  upstream's tools went with it; 0.6.2 is affected. A task group inside the
  SDK transport cancels the task that owns the connection when a request
  fails, and the proxy took that for a cancellation of the caller. That
  server is now recorded as failed (as `stm_proxy_health` reports it) with
  the transport's error, and startup goes on with the others. A reconnect to
  such an upstream now raises that error instead of `CancelledError`, so the
  background, config-change and mid-call reconnect paths treat it as a failed
  reconnect. The same misreading hit a connection whose upstream went away
  mid-session: the SDK cancels the owner then too, and closing that
  connection raised `CancelledError`, so `stop()` gave up before closing the
  remaining upstreams (measured against a real streamable HTTP upstream that
  was killed). Closing it now reports the unwind's error, which `stop()` and
  reconnect already log and move past. A caller that is itself cancelled
  still gets `CancelledError` (#1132, #1134).
- proxy: a tool call whose upstream reply arrived after the proxy manager had
  stopped raised a bare `KeyError`. It now fails with `ManagerStoppingError`,
  recorded as an `internal_error` metrics row. The refusal comes before
  compression, so such a call no longer reopens the selective or progressive
  stores that shutdown has just closed. **Behavior change**: during shutdown,
  an upstream error reply or a reply with no text block (empty, image-only,
  structured-only) that lands after `stop()` is now refused with
  `ManagerStoppingError` instead of being returned to the client;
  calls that finish before `stop()` are unchanged (#1119, #1124).
- proxy: a SELECTIVE or HYBRID call that had its upstream reply but was
  waiting for the selective compressor while the proxy manager stopped went on
  after shutdown and reopened the selective compressor and its pending store,
  leaving them open after teardown. It now fails with `ManagerStoppingError`
  like a reply that lands after `stop()`. Until `start()` runs again, a
  proxied tool call no longer rebuilds the selective compressor or the
  progressive store; the ratio guard's progressive and hybrid fallbacks then
  fall through to truncate, as on any other fallback failure (#1125, #1127).
- proxy: `stm_proxy_read_more` and `stm_proxy_select_chunks` reopen the
  configured SQLite pending store when no store is open yet, so keys issued
  before a restart stay readable. After the proxy manager stopped, that same
  path opened the pending store again and left it open after teardown.
  **Behavior change**: after `stop()` and until the next `start()`,
  `stm_proxy_read_more` answers "not found or expired" and
  `stm_proxy_select_chunks` answers "Selective compression not active"
  instead of reading the pending store; a running proxy is unchanged
  (#1128, #1129).
- metrics: a response whose annotated text blocks were kept apart instead of
  compressed recorded a `proxy_metrics` row with no strategy and no accounting
  basis. `mms stats` therefore counted it among the unclassified/legacy rows
  and warned about them. The auto-tuner counted it in a tool's calls, which
  diluted the violation rate and moved the p95 response size its budget
  advice uses, and `mms status`/`mms doctor` counted it toward tuning
  readiness. The row is now labelled
  `compression_strategy = 'none→metadata_bypass'` and stamped with the
  initial-response accounting basis, and `mms stats --json` gains a per-tool
  `tuner_calls` count. **Behavior change**: `mms stats` no longer warns about
  these rows, and tuner profiles and the readiness count exclude them. Rows
  written before this release are not relabelled and still count, so a tool's
  profile and readiness change only as labelled rows replace them
  (#1122, #1126).

## [0.6.2] — 2026-10-12

### Upgrade notes

- **Annotated text blocks keep their metadata, and multi-block ones are not
  compressed** (#1112, #1118). In a successful text-only response, a single
  text block's `annotations` and block `_meta` now survive compression and
  cache replay; before, such a result reached the client as plain text
  without them (error and mixed-content results already kept them). A
  successful response with two or more text blocks where any block carries
  `annotations` or `_meta` now keeps its
  block boundaries and skips cleaning, compression, surfacing and caching. Its
  text is cut at the tool's budget instead, with the truncation notice counted
  inside it; when `max_upstream_chars` is the lower or equal limit, the cut
  happens there and the guard notice follows it, as on other responses. On
  the default config, two annotated blocks of markdown (102,940 chars) deliver
  16,000 chars where 0.6.1 delivered a 2,740-char compressed view, and a
  400,000-char response 0.6.1 cut to 260,000 now delivers 16,000. To receive more, raise
  the tool's `max_result_chars` (or `max_result_tokens` when a token budget is
  set), and `max_upstream_chars` if that is the lower limit.
- **Response cache is cleared once, and warm calls can surface memories**
  (#1111). Cache schema v6 drops existing response-cache rows on first start;
  metrics and feedback are kept. Cached replies are bound to the upstream
  connection, so editing a server's URL, headers, transport or command no
  longer replays the old connection's reply. A cache hit now applies the
  surfacing size gate to the original cleaned length, as a cold call does, so
  memories can be injected on warm calls where they were not before.
- **A cancelled call no longer hides memories from the next one** (#1113).
  Cancellation while session context was being fetched used to leave the
  call's memories reserved, so the next call skipped them.
- **Dependency floors rise** (#1114, #1116). `pyjwt>=2.15.0` at runtime;
  `langgraph-sdk>=0.4.4` in the `langchain` extra; `opentelemetry-sdk` and
  `opentelemetry-exporter-otlp-proto-http` `>=1.45.1` in the `otlp` extra,
  which also fixes the startup crash on exporter 1.45.0 or later. With an
  OpenTelemetry credential provider configured, STM keeps the provider's
  session, so a redirected (3xx) export drops the batch without counting it in
  `export_failures`.

### Changed

- proxy: preserve text-block annotations and metadata through compression and
  cache replay. **Behavior change**: responses with multiple text blocks and
  any block metadata preserve their boundaries, including identical metadata,
  and bypass cleaning, compression, surfacing, indexing, extraction, and
  caching. Explicit `_context_query` does not override this policy. Their
  text is capped at the tool's compression budget (`max_result_chars`, or
  `max_upstream_chars` when lower) with no retention floor, filling blocks in
  order; a budget cut ends in a truncation notice that counts against the
  budget, while a `max_upstream_chars` cut appends the upstream guard notice
  after the limit, as on other responses. A token budget applies through its
  nominal char conversion. Raise the tool's budget to receive more, or return
  one upstream text block to retain compression and surfacing. See
  `docs/caching.md` for the full policy (#1112, #1118).

- surfacing: fetch session context before reserving memories for delivery.
  **Behavior change**: cancellation during scratchpad retrieval no longer
  suppresses undelivered memories on the next call; concurrent calls still
  deliver each unpinned memory at most once (#1113).

- proxy: bind cached replies to the active transport configuration and retain
  the cleaned source length for surfacing on cache hits. **Behavior change**:
  connection edits no longer replay another upstream's cached reply, and warm
  calls use the same surfacing size gate as cold calls. Cache schema v6 clears
  existing response-cache rows once; metrics and feedback remain intact (#1111).

- deps: raise the PyJWT security floor to 2.15.0 and the optional LangChain
  extra's langgraph-sdk floor to 0.4.4 to clear runtime and extras audit findings.
  **Behavior change**: installations resolve patched versions of these packages;
  langgraph-sdk remains optional. Refresh the development-only jupyterlab,
  notebook, and tornado locks to their audited patch releases (#1114).

- docs: README and the reference docs are refreshed for 0.6.1. Statements the
  code had moved past are corrected: `status` and `list` report every schema
  error by location and type, not only the first; an unreadable or non-UTF-8
  config file is described per command (`config validate` shows the full error,
  `doctor`, `status` and `list` only its type); `docs/cli.md` counts two opt-in
  tools, adding `stm_memory_propose`; and `docs/surfacing.md` names
  `stm_admin(action="surfacing_stats")` instead of the retired tool. Surfaces no
  document mentioned are added: the bare `mms hook` runtime flags, `mms
  selection feedback` in the gateway reference, every `scripts/stm_trial.py`
  option, outcome resolution as a separate library step, and the
  `~/.mms/import_state.toml` sidecar and lock file. Each correction and new
  surface above is pinned by a test. README gains a command map, checked
  against the `mms` click group, and links to the MCP tool, proxy JSON and
  selection-evaluation references, which no test requires (#1106).
  **Behavior change**: none external.
- docs: the reviewed-resume guide's install pins widen to `<0.7`, after the
  walkthrough was rerun with core 0.6.5 and memtomem-stm 0.6.1. The guide now
  names the pairs it was exercised with instead of implying every release in
  the range was, and sets `MEMTOMEM_STM_SURFACING__PREVIEW_MAX_CHARS=1200`,
  because each demo section is longer than the default 300-character preview
  and the adjacent snippets it promises did not render. The weekly
  compatibility advisory gains a core 0.6.5 row, verified locally first: the
  smoke passes with `--expect schema4`. README and `docs/surfacing.md` call
  0.6.5 the current Core (#1106). **Behavior change**: none external.

### Fixed

- otlp: with OTLP export enabled, startup failed with an `AttributeError` on
  `opentelemetry-exporter-otlp-proto-http` 1.45.0 or later, which a fresh
  `memtomem-stm[otlp]` install resolves since 2026-09-25: that release removed
  the private session attribute STM set to refuse redirects. The `otlp` extra
  now floors the SDK and exporter at 1.45.1, whose transport sends every export
  with redirects off, and STM passes its own requests session instead of
  touching exporter internals. That exporter counts a 2xx or 3xx status as
  delivered, so the session's response hook fails a 3xx export; it stays a
  counted `export_failures` entry as before. **Behavior change**: installations
  with OTLP export resolve OpenTelemetry 1.45.1 or later. With an OpenTelemetry
  credential provider configured, STM leaves the provider's session in place,
  so a 3xx drops the batch without being counted as a failure (#1116).

## [0.6.1] — 2026-09-29

### Upgrade notes

- **LLM compression callers must read a result object** (#1074, #1055).
  `await LLMCompressor.compress(...)` now returns
  `LLMCompressionResult(text, fallback_reason)` instead of `str`; the shared
  `last_fallback` attribute is removed. Read `.text` and `.fallback_reason`
  from each call's result.
- **Proxy CLI diagnostics and listing changed** (#1074, #1051). `mms list` adds a
  SOURCE column and env-only upstream rows; text table parsers should use
  `--json`. The existing JSON `servers` map still describes the file, while
  `effective_servers` and `server_sources` describe the runtime view.
  The text table removes URL userinfo, query strings, and fragments on every
  row and hides arguments on rows supplied by the environment; the raw JSON
  `servers` map retains file values.
  `mms status --json` adds `effective_server_count` (`null` if environment
  parsing prevents startup). Its `enabled` field now reports the runtime value
  after environment overrides whenever startup parsing succeeds, including
  when the file is valid. When a file fails validation, `list` and `status`
  show the env/default fallback the server actually uses, while retaining the
  file error and raw file counts. `list`/`status` now mark startup-rejected
  environments invalid and report `config_error` locations and type codes, without values, in
  place of the previous value-bearing messages. For file errors, run
  `mms config validate` locally for details.
- **`mms health` and `mms doctor` follow startup validation** (#1078, #1075). Their
  `config_error` / `config schema` detail is now the location and type summary
  `status` and `list` print, instead of the first schema error's message. A
  location can name a key, such as an env or header name, but never a value
  (#1102, #1085). An environment that startup rejects, such as
  `MEMTOMEM_STM_PROXY='[1]'`, now reports `config_valid: false` in `health` and
  FAILs `doctor`'s `config schema` check, so `mms doctor` exits 1 where it used
  to pass.
- **Probe errors name the exception type, not its message** (#1081, #1079). In
  `mms health`, `mms doctor`, `mms add --validate` and import validation, a
  failed probe now reads e.g. `ConnectError`, `MCPError` (`MCPError -32602 (Invalid params)` for
  a reserved JSON-RPC code, #1083) or
  `HTTP 401 (HTTPStatusError)` instead of the exception text, which could
  quote the request URL, an argument or part of a header back. Run the server
  command or reach the endpoint directly for the underlying message. In
  `health`/`doctor`, URLs drop their query string and fragment, and a URL the
  parser may have split wrongly shows as `<unparseable url>`, as does any URL with an `@`
  in its path or query. Doctor's
  `ollama_endpoint:<digest>` ID changes for a base URL with a query string or
  fragment: the digest no longer covers them, and the ID gains the use-site
  suffix that credentialed endpoints carry.
- **`mms health` and `mms doctor` hide the LTM server's launch arguments**
  (#1080, #1077). On the direct route to a stdio LTM server, the Surfacing
  Bootstrap line and the `doctor` `ltm` check show `<command> [args hidden]`, and `surfacing.ltm_server.args` in `--json` is
  one `<REDACTED>` per argument, so scripts can still count them. Read the
  `MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS` setting directly when you need the
  values. This is stricter than `mms list`, which hides only env-supplied
  upstream args and only in its text table.
- **Proxied tool errors and stored failure text name the exception type, not its
  message** (#1083, issue #1082). When a proxied call fails, the error the MCP client receives,
  the `proxy_metrics.error_message` row, the `startup connect failed` line in
  `stm_proxy_health`, and the `extract_error` / `index_error` columns now read e.g.
  `ConnectError`, `HTTP 401 (HTTPStatusError)` or `ValidationError: int_parsing`
  instead of the exception text, which could quote the upstream URL's query string,
  an argument or part of a header. Log lines about upstream connect, reconnect and
  cleanup failures change the same way. A JSON-RPC error the upstream returns
  reads `MCPError -32602 (Invalid params)` for the five reserved codes and
  `MCPError` otherwise; its message, which could quote the request back, is not
  shown. Failures STM composes itself — open circuit breaker, oversize response,
  overall deadline, lock timeout, policy denial, unknown server — keep their
  message. What the client receives for an upstream tool's `isError` result
  is unchanged; see #1084 below for its stored row.
- **Runtime log lines name the exception type, not its message** (#1088, issue #1082). Several
  warnings used to print the exception's message verbatim. This covers the LTM
  client's connect, search and reconnect lines, the "Surfacing degraded", webhook,
  LLM compression and extraction, auto-index, fact indexing and embedding-fallback
  warnings, background task failures, and tool-graph consult failures. They now
  read e.g. `RuntimeError` or `HTTP 401 (HTTPStatusError)`. The
  `ToolgraphStartupError` raised when a tool-graph failure hits a `fail_start`
  knob names the exception type the same way. STM's own description of a malformed
  core or embedding-provider reply keeps its text, e.g.
  `ResponseShapeError: core context_compose (schema 3) is missing required key(s): pinned`,
  because it names which side drifted and quotes no request data. Configured URLs in log lines (the LTM target, the
  LLM destination in the unscanned-compression warning) drop their query string
  and fragment, and the LLM destination masks userinfo, which it used to print
  raw. Tracebacks logged with these lines are unchanged (#1086). Policy-bundle
  errors keep their text; config-load failures are covered by the #1087 note
  below.
- **Text from the stores and from Core is shown by type, version or known
  value** (#1094, issue #1082). A SQLite error in the feedback or metrics DB — the
  `feedback tables: error` line and `surfacing.feedback_db.error` /
  `feedback_summary.error` in `mms health` and `mms doctor --json`, the
  `stm_proxy_health` feedback line, and `compression.error` / `surfacing.error`
  in `mms stats --json` — now reads e.g. `DatabaseError (SQLITE_CORRUPT)`
  instead of SQLite's message, which can quote a table name out of the schema
  or part of the statement. Every other place that renders an exception this
  way (proxied call errors, log lines) gains the same result-code suffix for a
  SQLite error that carries a result code; one without (constructed by hand)
  reads as its type alone. The LTM server's `version` shows only a version number: a
  `+local` label is dropped (`0.3.0.dev5+gabc` reads `0.3.0.dev5`), and
  anything that is not a version is not shown. `surfacing.ltm_server.runtime_profile`
  in `--json` keeps only the fields STM reads: `schema_version`,
  `config_state`, `search.rrf_k` / `rrf_weights` / `bm25_candidates` /
  `dense_candidates` / `enable_bm25` / `enable_dense` / `configured_mode` /
  `effective_mode`, `rerank.enabled`, `available` / `required_for` of the
  `fastembed` and `kiwipiepy` dependencies, and `missing_extras`. A string
  outside the set Core draws it from reads `unrecognized` (also in doctor's
  `ltm retrieval mode` detail), a malformed number or flag reads `null`, a
  list keeps only its known members, and `embedding`, `search.tokenizer`,
  `rerank.provider` and dependency versions are no longer included — read
  `mm status` in the LTM environment for them. Doctor still judges the
  profile as Core sent it; only what is printed changes. A profile whose
  `schema_version` is JSON `true` or `1.0` is no longer taken for schema 1, so
  doctor WARNs that the Core does not expose it and the report shows `null`. `mms health --json`
  and `mms doctor --json` gain `surfacing.runtime_profile_checks`, the same
  rows doctor prints.
  Core's search hints and compose warnings are logged and shown in
  `stm_proxy_stats` as a count (`last: 2 hint(s)`), not their text, and
  `TokenTracker.get_summary()` replaces `last_hints` with `last_hint_count`.
  Tracebacks are unchanged (#1086).
- **Config-load failures are shown by location, type or position**
  (#1097, #1087, #1089). The proxy config loader's warning lines, at startup and on
  every hot reload, now show the location and error type summary that
  `status`, `list`, `health`, `doctor` and `stm_proxy_health` already print,
  instead of pydantic's full message with `input_value=…`. Everywhere the
  loader's result appears (`config_error`, `proxy_config_error`, `config
  schema`), a read or decode error renders as its type name
  (`PermissionError`, `UnicodeDecodeError`) and a JSON syntax error as
  `JSONDecodeError (line L column C)`. `mms doctor`'s `config JSON` check
  reads `invalid JSON at line L column C`, `cannot read file: PermissionError`,
  or `not valid UTF-8`, where an undecodable file used to crash it. The
  commands that read the file directly first (`status`, `list`, `health` and
  the writers such as `add` and `remove`) print `Failed to parse <path>:
  JSONDecodeError (line L column C)` or `… UnicodeDecodeError`, and
  `Failed to read <path>: PermissionError` where an unreadable file used to
  end in a traceback (#1098, #1095). Run `mms config validate` for the full
  messages; it now reports an undecodable file as `not valid UTF-8: …`
  instead of crashing.
- **Upstream `isError` rows store a length, not the text** (#1100, #1084). When an
  upstream tool returns `isError: true`, the `proxy_metrics.error_message` row
  now reads `upstream isError (<n> chars)`, or
  `[upstream error: non-text error content]` when the result has no text. It
  used to hold up to 500 characters of the upstream's text blocks, joined,
  which can quote the request back: a URL query, an argument, part of a
  header. What the client receives does not change: the text,
  `structuredContent`, `_meta` and non-text blocks, within the existing
  `max_upstream_bytes` limit and lone-surrogate scrub. Read the upstream's
  message there.
- **Upstream results with a lone surrogate are delivered escaped** (#1104, #1101).
  A lone surrogate in any string STM forwards from an upstream tool result now
  reaches the client as its `\udxxx` literal. Before, a response with one outside a text
  block's `text` failed to serialize, and one in a block's `_meta` key arrived
  as U+FFFD characters. A response with no surrogate is unchanged.
- **Feedback DB path errors are reported, not raised** (#1096, #1092). A
  feedback DB path that cannot be looked up — an unreadable parent directory,
  a symlink loop, a name that is too long, no home directory for `~` — now
  shows as `feedback tables: error — <Type>` and in the readers' `error`
  fields. `stm_proxy_health` used to fail on it, and `mms health` collapsed the
  whole Surfacing Bootstrap block into one error line. A dangling symlink, or a
  file where a parent directory should be, still reads as missing.
- **`mms stats` and `mms doctor` report the surfacing opportunity log** (#1071).
  `mms stats` adds `withheld (holdout)` and `opportunities` lines and `mms doctor` an
  informational `surfacing opportunities` check, each only when there is
  something to count. The feedback DB's `surfacing_events` and
  `surfacing_opportunities` tables gain `arm` and `holdout_rate` columns, NULL
  for existing rows. With the default `holdout_rate` of `0.0` nothing is
  withheld.
- An empty tool filter now matches no tools in `mms tune` and
  `stm_tuning_recommendations`; omit the filter to analyze all tools. In particular,
  `mms tune --apply --yes --tool ""` no longer writes overrides for other tools (#1072, #1036).

### Fixed

- Match `mms list` and `mms status` validity to startup parsing, including
  rejected environment variables, without logging raw validation values
  from read-only diagnostics (#1074, #1051). **Behavior change**: see the upgrade
  notes above.
- Match `mms health` and `mms doctor` config validity to startup parsing,
  keep input values out of their validation errors (including the surfacing
  bootstrap section and its debug log), and stop `health`
  crashing on a `MEMTOMEM_STM_*` value settings cannot decode (#1078, #1075).
  **Behavior change**: see the upgrade notes above.
- Keep URL query strings and fragments, and free-form exception text, out of
  `mms health` and `mms doctor`. That covers probe errors from upstream, LTM
  and Ollama endpoints, the surfacing bootstrap error, and an unrecognized LTM
  state reported by the daemon (shown as `unknown`) (#1081, #1079).
  **Behavior change**: see the upgrade notes above.
- Keep configured values out of the rest of `mms health` and `mms doctor`
  (#1080, #1077): an upstream probe that the SDK rejects as invalid now reports the
  field location and error type (`invalid server entry: args.1 (string_type)`)
  instead of the pydantic message that quoted the rejected value, and a server
  reply that fails validation reads `invalid server response: …` the same way.
  Probe errors from upstream and LTM servers also scrub the configured
  launch arguments the way they already scrubbed `env` / `headers` values
  (values of four or more characters).
  **Behavior change**: see the upgrade notes above.
- Keep upstream exception text out of what a failed proxied call returns to the
  MCP client, the `proxy_metrics.error_message` row, the `stm_proxy_health`
  startup line and the `extract_error` / `index_error` columns. That text could
  quote the upstream URL's query string or fragment, an argument, or part of a
  header; a JSON-RPC error message from the upstream is no longer passed
  through either (#1083, issue #1082). **Behavior change**: see the upgrade
  notes above.
- Keep exception text and URL query strings out of runtime log lines: the LTM
  client, surfacing, webhook, LLM compression and extraction, indexing,
  embedding-fallback, background-task and tool-graph warnings. The
  unscanned-compression warning no longer prints the LLM destination's userinfo
  (#1088, issue #1082). **Behavior change**: see the upgrade notes above.
- Keep SQLite error messages, the LTM server's free-form `version` and
  `runtime_profile` fields, and Core's hint text out of `mms health`,
  `mms doctor`, `mms stats`, `stm_proxy_health`, `stm_proxy_stats` and the
  hint log line (#1094, issue #1082). **Behavior change**: see the upgrade notes above.
- Keep rejected config values, and the paths and bytes quoted in read or
  decode errors, out of config-load failures, and stop `mms doctor` crashing on a config file that
  is not valid UTF-8 (#1097, #1087, #1089). **Behavior change**: see the upgrade
  notes above.
- Stop the proxy CLI crashing on a config file it cannot read, and
  `mms config validate` on one that is not valid UTF-8; render the CLI's own
  parse errors the same way (#1098, #1095). **Behavior change**: see the upgrade
  notes above.
- Report a feedback DB path that cannot be looked up in the feedback readers'
  `error` field instead of raising it, so `stm_proxy_health` no longer fails on
  it and `mms health` keeps the rest of the Surfacing Bootstrap block, LTM
  status included (#1096, #1092). **Behavior change**: see the upgrade notes
  above.
- Store a fixed summary instead of an upstream `isError` result's text in
  `proxy_metrics.error_message` (#1100, #1084). **Behavior change**: see the upgrade
  notes above.
- Deliver an upstream tool result that carries a lone surrogate outside a text
  block's `text` (#1104, #1101). The ingest scrub escaped only that text,
  `structuredContent` when it is an object, and the result's `_meta`. A
  surrogate in any other string failed the whole response when it was
  serialized: in a block's `_meta` or `annotations`, in any string of an image,
  audio, resource link or embedded resource block, and, on an `isError`
  result, in a non-object `structuredContent` or in `resultType`. (A successful
  result does not carry those two fields to the client, before or after this
  change.) It is now delivered as its escaped
  `\udxxx` literal, as block text has been since #773. A surrogate in a block's
  `_meta` key used to reach the client as U+FFFD replacement characters and is
  now escaped the same way. Responses with no surrogate are unchanged.
  **Behavior change**: see the upgrade notes above.
- Keep each LLM compression fallback reason with its own result so
  overlapping calls cannot mislabel proxy metrics (#1074, #1055).
  **Behavior change**: see the upgrade notes above.
- Honor empty tool filters in compression tuning recommendations and report counts
  (#1072, #1036). **Behavior change**: see the upgrade notes above.

### Added

- **Randomized surfacing holdout, off by default.** `MEMTOMEM_STM_SURFACING__HOLDOUT_RATE`
  (default `0.0`, clamped to `0.0`–`0.5`) withholds a random share of eligible hook-path
  injections so a trial can measure whether surfacing changes what the agent does next.
  A withheld call returns the tool response unchanged but writes the same rows a shown
  call does; `surfacing_events` and `surfacing_opportunities` gain `arm` and
  `holdout_rate` columns. Only Claude Code hook calls through the shared daemon are drawn;
  the proxy path never is. `surfacing_stats`, `mms stats` and `mms doctor` count only
  shown events as surfacings and report withheld ones separately, and `mms stats` /
  `mms doctor` now also show the opportunity log. With the default rate no injection is
  withheld (#1071). **Behavior change**: see the upgrade notes above.
- **Trial extractor for the holdout** (`scripts/stm_trial.py`, repository only). A daily
  run copies hashed transcript ledgers, output and injection 4-grams, and every drawn
  event into `~/.memtomem/stm_trial.db` before Claude Code prunes the transcripts;
  `--freeze` ends the burn-in with a frozen snippet stoplist and `--purge --yes` deletes
  the database. The HMAC key is read from `stm_feedback.db` (new read-only
  `load_hmac_key`) and never copied; no path, id or text is stored in the clear (#1073).
  **Behavior change**: none external.
- **Outcome resolution for the holdout trial** (`memtomem_stm.surfacing.trial.resolve`).
  A pure function over the extractor's rows, loaded with `load_resolve_inputs` in
  `scripts/stm_trial.py`. For every eligible memory of a drawn event it returns
  whether the agent opened the memory's file in the next 12 calls within 600 s, whether
  it reused the memory's text only after the injection, whether a later block showed the
  memory again, and whether the block was delivered. It also returns missing-outcome
  statuses and integrity flags. Reads only the transcript file the event's host ids name,
  and nothing on the filesystem (#1076). **Behavior change**: none external.

### Changed

- docs: the location and type summary that config validation errors print is
  described as keeping field and key names and dropping values, not as
  value-free. `SECURITY.md` gains a "Validation error locations" bullet naming
  the keys a location can carry, and the validation helper's docstring states
  that data keyed by secrets must use `exception_summary` instead (#1102, #1085).

## [0.6.0] — 2026-09-26

### Upgrade notes

- **Surfacing now writes one opportunity row per call it considers** (#1068). Engines
  with a feedback tracker (the shared daemon, and the proxy with `feedback_enabled`) queue
  a `surfacing_opportunities` row for every call that entered surfacing, including
  the ones it declined, at about 320 bytes a row, deleted with `stats_retention_days`.
  Rows hold counts about the arguments, never their keys or values. The write is
  fire-and-forget and no response waits on it. Opt out with
  `MEMTOMEM_STM_SURFACING__OPPORTUNITIES_ENABLED=false`, or keep a share with
  `opportunities_sample_rate`. `stm_surfacing_stats` now reads its stored counts on a
  worker thread, since counting the new table scans every retained row (about 0.4 s
  per million rows, measured), and gains an `Opportunities` line
  and two healthy skip reasons, `empty_render` and `cancelled`. `empty_render` now
  counts as a completed search in the health verdict, so a process that hit it gains
  attempts it did not count before; a process whose only calls were cancelled now
  shows `insufficient data` where it showed no verdict.
  Until an upgraded process opens `stm_feedback.db`, `mms doctor` reports the new
  table as missing.
- **RRF results now show `[related]` and `[strong]`** (#1064, #1034). The relevance bucket
  split `[min_score, 1.0]` into thirds, but hybrid RRF scores cluster below the
  default two-leg reference score `2/61` (about 0.033), far under the old `[related]`
  boundary of about 0.345. For results stamped `rrf` the band now ends at
  `sum(rrf_weights) / (rrf_k + 1)`. The LTM adapter computes it from the `runtime_profile`
  of the core session that served the search and stamps it on each result, and the
  daemon forwards the stamp. It is `2/61` when the profile is missing or invalid, or
  when an older daemon omits the stamp. Replaying
  4,708 recorded `rrf` scores at the default `min_score` gives 3,245 `[strong]`,
  1,194 `[related]` and 269 `[weak]`, where all 4,708 were `[weak]` before.
  Results without a `score_scale` stamp (compact format, older cores) keep the
  `[min_score, 1.0]` band.
- **Auto-tune no longer raises `min_score` past the best score a batch can deliver**
  (#1062). A raise was capped only by `auto_tune_score_ceiling` (default `0.05`),
  which is above the default two-leg reference `2/61` (about 0.0328). Starting from
  the default `0.017`, eight raises reached `0.033`, which filtered out every two-leg
  result for that tool unless Core's rescue leg or a boost lifted it. Raises, and the
  threshold each search filters with, are now also capped at the batch's reference
  rounded down to the precision Core sends scores at: an `rrf` result's
  `score_ceiling` stamp (or `2/61` without a valid one) at 4 places (`2/61` → `0.0327`),
  and `2/61` at 2 places (`0.03`, the top compact score) for results without a
  `score_scale`. A `min_score` above that cap is kept. Stored adjustments are not
  rewritten: a tool already tuned above the cap filters at the cap from its next
  search on, while `stm_surfacing_stats` keeps showing the stored value. This applies
  to the proxy and to the daemon when `hook.record_feedback_events` is on (otherwise
  the daemon does not tune). A Core with non-default fusion weights and no usable
  `runtime_profile` is still capped at the `2/61` baseline, the assumption the default
  `min_score` already makes; `mms doctor` reports the missing profile.
- **The hook↔daemon protocol is now v8** (#1063). The `surface` payload carries the
  host's `session_id`, `cwd`, `tool_use_id` and `agent_id` (Claude sends `agent_id` only
  inside a subagent). The surfacing event row stores the three ids (see *Added*, #1066);
  none is logged and `cwd` is never stored. The version is part of the daemon
  fingerprint, so after upgrading the hook starts a new v8 daemon. A running v7 daemon
  keeps running beside it until it idles out. A daemon pinned with
  `idle_timeout_seconds=0` never idles out, so stop it with `mms daemon stop --all`; on
  Windows that command cannot terminate it, so end the process from Task Manager instead.
- **A plain-text cut that nearly meets the retention floor is delivered as is** (#1044, #1038).
  Before, a truncation that fell a few characters short of the floor (a boundary cut or
  rounding) switched the response to progressive delivery: a first chunk with a
  `stm_proxy_read_more` footer. Such a response now arrives as one truncated result of
  at least the floor. For example, 30,000 characters of `"word "` with
  `compression="truncate"`, `max_result_chars=1000` and the 0.65 floor used to arrive
  as a 4,146-character first chunk and now arrives as 19,500 characters.
- **Explicit progressive compression rows record the first delivered response**
  (#1039). `compressed_chars` used to be the whole cleaned text on this path, so
  its saved ratio was 0%. When the response is chunked, it is now the first chunk
  plus its footer, the same basis progressive fallback already used. For example, a
  21,650-character JSON response at the default chunk size records 4,142
  characters, a ratio of 0.19 instead of 1.00. A response that fits one chunk still
  records its full length. `mms stats` saved percentages rise for tools whose
  explicit progressive responses are chunked. Existing rows are not rewritten.
- **Tuning ratio advice ignores rows of unknown accounting** (#1039). The
  `max_result_chars` reduction advice and the reported average ratio now read only
  rows recorded on the new basis. A tool with only older rows gets no ratio-based
  advice until new calls accumulate. Before this change, an explicit progressive
  tool's 1.00 ratio could produce advice to shrink a `max_result_chars` that this
  path does not read.
- **An explicitly configured server `max_result_chars` of 8000 now applies**
  (#1048, #1040). That one value was read as if the field had been omitted, so the
  server inherited the model-aware global instead — commonly the 16,000-character
  `default_max_result_chars`. Adjacent values were unaffected: 7999 resolved to
  7999 and 8001 to 8001. Configurations written by earlier versions of `mms add`
  and `mms init` carry that literal, so those servers drop from 16,000 to 8,000
  characters on upgrade. Nothing is rewritten automatically: delete the server's
  `max_result_chars` to restore inheritance, or set the value you want. An entry
  that also carries a token budget is unaffected, because a token budget outranks
  a character one — `mms init --lang ko` entries stay at 3,700 characters.
- **`mms add --max-chars` no longer has a default** (#1048). It used to write
  `8000` into every generated entry whether or not you passed the flag, and
  `--help` advertised `[default: 8000]`. The field is now written only when the
  flag is passed, and the entries generated by `mms init` (imported, demo, and
  manually entered) and by `mms project` registry import omit it as well. A newly
  added server therefore inherits the global budget — 16,000 characters by
  default, which is what those entries already resolved to in practice.
- **`mms tune` no longer advises a budget a strategy never reads** (#1050, #1042). A tool
  whose resolved strategy is `none` or an explicitly configured `progressive` gets
  no `max_result_chars` recommendation, because neither path consults that budget:
  passthrough delivers the cleaned text and progressive delivers by `chunk_size`.
  Such a tool previously saw advice like `max_result_chars: 50000 -> 11000` with a
  reason claiming it would save context. Every other strategy is unaffected —
  `truncate`, `extract_fields`, `schema_pruning`, `skeleton`, `llm_summary`,
  `selective`, `hybrid`, and `auto`, which reads the budget when it selects. The
  strategy is read from the current configuration, so a tool pinned since its calls
  were recorded is judged by what it runs now. `compression` strategy
  recommendations are unchanged.
- **An explicit `retention_floor` now applies even with `min_result_retention: 0`**
  (#1049, #1041). Setting the global floor to zero used to disable every
  server-level and per-tool `retention_floor` with it, so the documented override
  could not re-enable preservation for one tool. A tool configured that way now
  stops truncating below its floor — at `1.0` its responses are preserved in full
  where they were previously cut to the character budget. Configurations with no
  explicit floor are unaffected, and an explicit `retention_floor: 0` remains the
  opt-out at that level.
- **`mms list` shows inherited compression strategies** (#1052, #1043). The COMPRESSION
  column used to print the file's `compression` value, or `auto` when the server
  omitted it — so a server inheriting `default_compression: none` displayed `auto`
  while running with compression off. It now shows the resolved server default,
  with `MEMTOMEM_STM_PROXY__*` environment overrides applied, and `unknown` when
  the configuration fails validation. Tables with at least one server gain a
  footer line, `COMPRESSION shows the resolved server default; tool overrides may
  differ.`, followed by one `"server"/"tool": strategy (tool override)` line per
  explicit tool-level `compression`. `--json` keeps the `servers` map unchanged
  and adds `effective_compression`, keyed by server name, with `strategy`,
  `source` (`server` or `global`), and `tool_overrides`; it is `{}` for an invalid
  configuration. A script that parsed the text table's COMPRESSION column reads
  different values for servers that omit `compression`.
- **`mms stats` counts in-pipeline failures as errors** (#1053, #1045). A `lock_timeout` or
  `internal_error` row recorded by the proxy's own call path now has `is_error = 1`,
  so the error count in `mms stats` and the tuner's error totals rise for tools that
  hit these failures. Rows recorded before the upgrade are not rewritten.
- **Responses quoting the progressive footer are cached** (#1054, #1046). An upstream
  result that contains `\n---\n[progressive: chars=` without a
  `stm_proxy_read_more(key="…")` call used to miss the cache on every call; identical
  calls now hit it, and the row survives restarts.
- **A malformed embedding response is no longer cached** (#1058, #67 follow-up). The
  embedding scorer checked that it got as many vectors as it sent texts, never that
  each one was a vector, so a reply such as
  `{"embeddings": [[0.1, 0.2], "not a vector", [0.3, 0.4]]}` satisfied the count and
  was written to the embedding cache. Measured with three texts: three entries
  cached, one of them a string; the next identical call issued **zero** HTTP
  requests and fell back to BM25 again, logging `can't multiply sequence by non-int
  of type 'float'`. Relevance scoring for those texts stayed degraded until the
  process restarted, with no request left to blame. Three shapes were reaching the
  cache, each passing the check above it: a non-list element, a list whose
  *components* were not numbers (`[["bad", 0.2]]`), and two batch shapes that
  satisfied the vectors-per-text count — `[[], [], []]`, which scores everything
  0.0, and vectors of differing dimensions, where `zip` stops at the shorter one
  and a 1-D against a 2-D vector scored a confident **1.0**. The last two raised
  nothing at all, so no fallback was counted and no line was logged; the first two
  were caught later, inside the cosine computation, which did log a BM25 fallback
  but named the arithmetic rather than the response. All are now rejected before
  the cache write, so the next call retries the provider and recovers as soon as
  the provider does. The dimension check spans the **cache** as well as the batch:
  a query cached by an earlier call and a section fetched now are compared to each
  other, and the batch check alone could not see that. Where a provider states the
  order with `index`, the indices must be integers forming exactly the requested
  permutation — `[0, 0, 2]` used to sort without error and cache vectors with no
  correspondence to the inputs. A response that omits `index` on some entries is
  still accepted in input order, unchanged (#68). Well-formed responses are cached exactly as before;
  the component validation measured 0.41 ms for 8,064 components (21 texts at 384
  dimensions), against an HTTP round trip.
- **A change in embedding dimension discards the cache** (#1058). One
  `(provider, model)` pair has one embedding dimension, so a batch arriving at a
  different one means the model answering changed and every vector already held came
  from a different model. That batch is refused and the cache is dropped with it.
  Without the drop the mismatch was permanent: two internally uniform batches of
  different dimensions each passed their own check and were both cached, and three
  later calls that mixed them produced three BM25 fallbacks and **zero** HTTP
  requests against a healthy provider. The next call now re-fetches and recovers.
  Steady traffic is unaffected — the cache is kept and no extra request issued.
- **Cosine similarity no longer overflows to `nan`** (#1058, #67 follow-up). `1e308` is a
  finite number a provider can serialise, but `1e308 ** 2` is not, so two identical
  vectors scored `nan` — neither high nor low, and unpredictable under sorting.
  Each vector is now divided by its own largest magnitude before multiplying, which
  cancels exactly in the ratio, so ordinary similarities are unchanged (pinned by
  test).
- **An empty LLM summary no longer replaces the response with nothing** (#1056,
  #67 follow-up). A provider answering `200 OK` with an empty or whitespace-only
  completion passed every guard #67 added — `isinstance(content, str)` is true for
  `""` — and `LLMCompressor.compress()` returned that empty string through its
  success path with `last_fallback` left at `None`. **This only reached the client
  when the retention floor was disabled.** Measured end to end on a 5,599-character
  response: with `min_result_retention: 0` and no per-tool `retention_floor`, the
  recorded row was `compression_strategy = llm_summary`, `compressed_chars = 0` — the response was
  destroyed and nothing in the row said a fallback had happened. It is now
  `llm_summary→llm_empty_fallback` with 191 characters, the truncated original.
  With a floor set, what changes depends on the budget. The pipeline's ratio guard
  fires when the compressed result falls below the floor, and the truncated
  original may or may not clear it. Measured on the same response at the default
  `0.65`: with `max_result_chars: 200` the 191-character fallback is still far
  below the floor, so the guard replaces it exactly as before
  (`llm_summary→progressive_fallback`, 4,139 characters, unchanged); with
  `max_result_chars: 5000` the 4,993-character fallback clears the floor, the
  guard no longer fires, and the row becomes `llm_summary→llm_empty_fallback` with
  854 more characters preserved and the real cause named. Both are pinned. All three providers (`openai`, `anthropic`,
  `ollama`) were affected. Like `llm_overlength` this does not fail the circuit
  breaker — the endpoint answered, the model produced nothing usable — so repeated
  empty completions keep calling rather than opening it. Rows recorded before the
  upgrade are not rewritten, and a script matching on the fallback label set gains
  one member.
- **Anthropic responses are read from every text block, not `content[0]`**
  (#1057, #67 follow-up). A response whose first block is `thinking` or `tool_use` — what
  extended thinking produces, and what a compatible gateway can forward — was
  rejected as missing `content[0].text`, so compression fell back to truncation and
  extraction to the heuristic even though the answer sat in the next block. Such a
  response now yields its summary. A long answer split across several text blocks
  is joined with a blank line instead of silently delivering only the first block.
  A block carrying no `type` still counts as text, so OpenAI-compatible gateways
  that omit the field are unaffected. A response holding no text block at all is
  rejected as before, with a message naming that instead of the missing index.
- **An empty extraction response takes the heuristic** (#1057, #67 follow-up). An
  empty or
  whitespace-only completion parsed to zero facts and returned as if the model had
  found nothing, which is indistinguishable from a genuinely empty result. It now
  falls back to heuristic extraction and logs a warning. The circuit breaker is
  unaffected — the endpoint answered, so this is a model-quality event, the same
  judgement `llm_empty` makes on the compression side.
- **Extraction stops mining prose for a fact array** (#1057, #67 follow-up). The
  0.5.2 parser tried the whole response, then each non-greedy `\[[\s\S]*?\]` match, and
  extracted from the first that parsed. That selection had inputs that picked the
  wrong array: a nested `tags` array (part of the schema the prompt asks for) cut the
  match short, so a prose-wrapped answer came back as an empty result, and a decoy
  array in an example sentence won over the intended one (measured: `For example
  [{"content":"wrong"}]. The facts: [{"content":"intended"}]` extracted `wrong`). The
  failure is facts that are silently **wrong** or missing, on their way into
  long-term memory. Only the whole response is parsed now, with a markdown fence
  stripped. **A response wrapped in prose is no longer extracted from** — it is
  reported unreadable and the heuristic extractor answers instead, which is a
  behavior change for models that narrate around their JSON. `_parse_facts_json`
  now distinguishes unreadable (`None`) from an empty fact array (`[]`); a model
  that read the response and found nothing is still respected, and the heuristic
  does not override it.
- **A malformed Anthropic text block is rejected instead of skipped** (#1057,
  #67 follow-up). 0.5.2 read only `content[0]`, so a later `text` block whose `text`
  was missing or not a string was ignored whenever the first block was well formed.
  Now that every text block is read, such a block sends the response to the normal
  fallback, on both the compression and the extraction side, instead of returning the
  well-formed blocks as a complete answer. Deliberately non-text block types
  (`thinking`, `tool_use`, `server_tool_use`) are still skipped, and a block carrying
  no `type` still counts as text.
- **A fact array whose entries are all unusable takes the heuristic** (#1057,
  #67 follow-up). Entry-level shape is now checked: `content` must be a string and
  `tags` a list. In 0.5.2, `[null]`, `[{"oops": 1}]` and
  `[{"content": "a", "tags": null}]` parsed to an empty result, which claimed the
  model had read the response and found nothing, and `[{"content": null}]` became a
  fact whose text is `None`. All four are now unreadable and the heuristic answers.
  A malformed entry among good ones is skipped; a `"content": null` entry there is no
  longer kept as `None`.

### Added

- **The hook sends the host's call identifiers to the daemon** (#1063). Every adapter
  reads `session_id`, `cwd`, `tool_use_id` and `agent_id` from the hook payload's
  standard keys when they are non-empty strings (`None` otherwise; host-specific
  aliases such as Cursor's `conversation_id` are not mapped) and passes them through
  `SurfacingEngine.surface()`. They are never logged. `PROTOCOL_VERSION` is now 8.
  **Behavior change**: see the upgrade notes above.
- **Surfacing events record where and how they were delivered** (#1066). Each
  `surfacing_events` row gains `tool_use_id`, `host_session_id` and `host_agent_id`
  (the hook's ids for the call, `NULL` on the proxy path), `injected_chars`,
  `id_advertised` and `header_digest`. A new `surfacing_memory_paths` table holds one
  row per delivered memory with keyed hashes of its source path and preview text,
  never the path or text itself. The hashing key is created per install in a new
  `stm_meta` table. `stm_feedback.db` grows by about 1.8 KB per delivered memory,
  bounded by `stats_retention_days`. Existing rows read `NULL` in the new columns.
  The migration now runs as one locked transaction, so two processes upgrading the
  same file at once no longer race each other.
- **Surfacing logs every call it considers, not only the ones it delivers** (#1068). A new
  `surfacing_opportunities` table records one row per call that entered surfacing,
  labelled with how it ended: `surfaced`, `skip:<reason>`, `empty_render`, or
  `error:<kind>`. It also holds the event id the call tried to write, the hook
  session, the shape of the arguments and a digest of the extracted query. The
  shape is the number of arguments, a path's depth and, for a common file type, its
  extension. No argument key or value is stored.
  Until now the skips existed only in in-process counters, which the daemon loses
  when it exits. Two exits that recorded nothing now have a skip reason:
  `empty_render` (the formatter rendered no bullet) and `cancelled` (the call was
  cancelled before a decision; the cancellation still propagates). The health
  verdict counts `empty_render` as a completed search, like `no_results_*`, and
  leaves `cancelled` out. `RelevanceGate.should_surface` now returns a falsy
  `GateRejection` carrying the rejecting `SkipReason` instead of `None`, so a
  caller that tests the result for truth still reads a refusal as one. The
  stats-retention sweep now rolls back as a whole when one of its deletes fails;
  before, the deletes that had already
  run were committed by the next unrelated write. New settings:
  `opportunities_enabled` (default `true`) and `opportunities_sample_rate` (default
  `1.0`). **Behavior change**: see the upgrade notes above.

### Fixed

- **Auto-tuned `min_score` stays at or below the best score a batch can deliver**
  (#1062) — `AutoTuner.maybe_adjust` capped a raise only at `auto_tune_score_ceiling`,
  a bound written for a `[0, 1]` scale, the same class as #1034. Once the tuned value
  crossed `2/61`, the filter `score >= min_score` rejected every unboosted two-leg
  result, so the tool surfaced little or nothing and drew few ratings to walk it back.
  The engine now derives a cap per batch and floors it to the precision Core delivers
  scores at (`round(score, 4)` in the structured JSON, `{score:.2f}` in the compact
  text): an `rrf` batch's `score_ceiling` stamp, or `2/61` without a valid stamp, to
  4 places; `2/61` to 2 places for a batch without a `score_scale`; no cap for an
  empty batch or one with a named non-RRF scale (which reaches the tuner only when
  `scale_gated_min_score` is off). The effective cap is
  `min(auto_tune_score_ceiling, max(cap, min_score))`. The filter reads the tuned value
  capped at its own batch's cap; a raise stops there and never lowers the stored
  value, and a lower steps down from the applied value. The stored value is never
  rewritten to a cap, because the adapter stamps the `2/61` baseline when a session
  has no usable profile, so a stamp alone does not prove the fusion weights. A sweep
  over `rrf_k`, `rrf_weights` and both formats pins that a result both legs rank
  first always passes. **Behavior change**: see the upgrade notes above.

- **Relevance buckets for RRF results span the RRF score range** (#1064, #1034) — bucket
  boundaries were thirds of `[min_score, 1.0]`, but hybrid RRF scores sit below
  `2/61` (about 0.033) with the default fusion, so every `rrf` result was labelled
  `[weak]`. The band for `rrf` results now ends at the `score_ceiling` the LTM adapter
  stamps from the serving session's `runtime_profile` (`2/61` without a valid one).
  **Behavior change**: see the upgrade notes above.
- **Embedding responses are parsed defensively, and the reason is logged**
  (#1058, #67 follow-up) — `_embed_ollama` and `_embed_openai` indexed straight into the parsed
  body: `resp.json()["embeddings"]`, `resp.json()["data"]` and `d["embedding"]`.
  This is the same unchecked-access class #67 fixed for the chat-completion paths
  and left untouched here. An Ollama error envelope raised `KeyError('embeddings')`,
  a non-object body raised `TypeError`, and three shapes (`embeddings` null, a
  string, or a list holding a non-vector) returned garbage downstream instead of
  raising at all. `score_sections` logs the exception **message and nothing else**
  — a deliberate choice, so an expected fallback does not bury real errors — which
  made `'embeddings'` the operator's entire signal: it named neither the provider
  nor what the body held. Each level is now type-checked and the `ValueError` names
  the provider and the field, plus the offending index when an element is at
  fault and the keys the body carried when a top-level field is missing. The BM25
  fallback is unchanged. **Behavior change**: see the upgrade notes above.
- **An empty LLM completion takes the truncate fallback** (#1056, #67 follow-up) —
  the
  guards added for #67 reject a missing or non-string `content`, but an empty
  string is a string, so it flowed through `compress()`'s success path and the
  caller received nothing. `compress()` now checks the returned summary for
  content once, next to the `llm_overlength` clamp, rather than in each of the
  three provider methods: one site covers every provider, and the event keeps its
  own label instead of being folded into `llm_error`, which would also have failed
  the circuit breaker and then misreported the cause as `circuit_breaker`. The
  pipeline's retention ratio guard caught the empty result whenever the truncated
  fallback also fell below the floor, which is why a small `max_result_chars`
  shows no change; the cases that differ are a disabled floor and a budget large
  enough for the fallback to clear it. All three are pinned by tests. **Behavior change**: see the upgrade notes above.
- **Malformed provider payloads raise a descriptive error, not `AttributeError`**
  (#1057, #67 follow-up) — the guards added for #67 checked that a container was
  present,
  never that it held the type they then indexed into. `{"choices": [null]}`, a bare
  string where the message object belongs, and a JSON body that is not an object at
  all each crashed with an `AttributeError` from inside the provider method, naming
  only the type it happened to get (`'NoneType'`, `'str'`, `'list'` — `object has
  no attribute 'get'`) — the opaque failure #67 set out to remove, one level
  deeper. `base_url` is user-configurable, so these shapes arrive from
  OpenAI-compatible gateways. The fallback behavior is unchanged (the caller
  already caught them); the log line now names the defect. Both the compressor and
  the fact extractor were affected, and both are fixed.
- **Anthropic text blocks are selected by type** (#1057, #67 follow-up) —
  `content[0]` was
  read regardless of what the block was. **Behavior change**: see the upgrade notes
  above.
- **Fact extraction parses the whole response, not the first bracketed match**
  (#1057, #67 follow-up) — the non-greedy array search picked a decoy array over the
  intended one and cut a match short at a nested `tags` array. A markdown fence is
  still stripped; a response wrapped in prose is now unreadable and takes the
  heuristic. **Behavior change**: see the upgrade notes above.
- **Unusable extraction output takes the heuristic instead of passing as a result**
  (#1057, #67 follow-up) — an empty or whitespace-only completion and a fact array
  whose entries are all malformed (`[null]`, `[{"content": "a", "tags": null}]`)
  parsed to an empty result, as if the model had found nothing, and
  `[{"content": null}]` became a fact whose text is `None`. These now fall back to
  heuristic extraction. An Anthropic response with a malformed later `text` block,
  which 0.5.2 ignored, now takes the normal fallback on both the compression and the
  extraction side. **Behavior change**: see the upgrade notes above.
- **Explicit progressive and progressive fallback share one accounting basis**
  (#1039) — both now record the initial response text: compression footers are
  included, while surfacing, later index annotations, non-text content, and MCP
  envelope metadata are excluded. Progressive read telemetry records the delivered
  content length reported by the chunker instead of splitting the rendered text on
  the footer token, which miscounted content containing that token. Repeated,
  overlapping, and offset-zero reads each count again, and reads past the end or
  with an unknown key record nothing. `stm_admin(action="progressive_stats")` adds
  initial and follow-up payload volumes and a count of legacy read events without a
  creation/follow-up marker, all from one query. `mms stats` states that it
  measures initial text before surfacing and excludes follow-up reads. It warns
  about successful MCP rows of unknown accounting. The `--json` summary adds
  `initial_response_calls`, `unclassified_mcp_calls`, and a `measurement`
  description. Error and no-payload rows never trigger that warning. Both stores
  gain a nullable provenance column through an additive migration; `mms stats`
  still opens the database read-only. **Behavior change**: see the upgrade notes
  above.
- **A server budget equal to the schema default is a stated budget** (#1048) —
  `effective_max_result_chars()` compared the configured value against
  `UpstreamServerConfig`'s field default rather than asking whether the field was
  supplied, so the one value equal to that default could not be stated. It now
  reads `model_fields_set`, the same signal `compression` already uses to separate
  a stated strategy from an inherited one, and the distinction survives file
  loading, the `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__*` environment overlay, and
  the CLI's own load/save path. Tool overrides, token-budget precedence, retention
  floors, and model-aware global scaling are unchanged. Every config generator
  stopped emitting a budget the operator never stated, so honoring the field does
  not halve the budget of newly generated servers. **Behavior change**: see the
  upgrade notes above.
- **Budget recommendations respect the strategy in force** (#1050, #1042) — H1, H2, and
  the feedback-driven `max_result_chars` action gated only on a per-tool token
  budget, so a tool running `none` or explicit `progressive` was advised to change
  a character budget its delivery path never reads. All three now share one
  `budget_applies` gate that also resolves the current strategy through the
  tool/server/global precedence `effective_compression_pair()` defines — the
  recorded strategy of the sampled calls does not decide it. This closes at the
  recommendation the gap #1039 left pinned at the ratio: an explicit progressive
  response that fits one chunk still records a 1.00 ratio, but no longer produces
  budget advice from it. **Behavior change**: see the upgrade notes above.
- **A disabled global retention floor no longer disables explicit ones** (#1049) —
  the compression pipeline consulted the resolved tool/server `retention_floor`
  only after `min_result_retention > 0` had already passed, so a global zero made
  every explicit override inert. The gate now admits a stated floor on its own.
  The precedence itself is unchanged and documented: a tool floor overrides a
  server floor, which overrides the global size-based ladder; `null` inherits and
  an explicit `0` opts that level out. Because a stated floor always takes the
  first branch inside the block, the ladder is unreachable through the new
  condition — the only inputs whose behavior changes are those with a global zero
  and an explicit floor. **Behavior change**: see the upgrade notes above.
- **Boundary cuts no longer miss the retention floor by a few characters** (#1044, #1038) —
  the pipeline raised the compressor's budget to `int(length × floor)` and then
  rejected any result below the unrounded floor. A sentence or word boundary, or the
  rounding itself, left results short by under a character to 30 characters in the
  reported cases, and each one was replaced by progressive delivery. The minimum is now
  rounded up to a whole character and passed
  to plain-text truncation (the `truncate` strategy, `llm_summary` without an LLM
  configured, the schema-pruning and skeleton plain-text fallbacks, store-error
  degradation and the terminal truncate tier), which picks a boundary only at or above
  it and otherwise cuts at the budget. The ratio guard itself is unchanged: a result
  that still falls short, such as a structural or tail-anomaly cut, takes its fallback
  as before, while `selective` tables of contents and store-error degradation stay
  exempt from it. **Behavior change**: see the upgrade notes above.
- **`mms list` resolves compression through the shared resolver** (#1052, #1043) — the
  table read `cfg.get("compression", "auto")` from the raw file, so it ignored
  `default_compression` and the environment overlay. It now validates one
  env-merged snapshot of the configuration and resolves each server through
  `effective_compression_pair()`, the function the proxy and the tuner call, so
  the displayed default and the validity warning come from the same input. The
  `source` label reads `compression_source()`, the predicate
  `effective_compression()` now resolves with, rather than a copy of it. An
  explicit server `compression`, including `auto` over a global `none`, still
  wins. Not covered: an environment the server refuses at startup can still list
  as valid with a resolved strategy, as `config_valid` already could before this
  change (#1051).
  **Behavior change**: see the upgrade notes above.
- **Pipeline lock-timeout and internal-error rows count as errors** (#1053, #1045) — an
  exception that escaped the guarded call path without being recorded elsewhere
  (a pipeline stage, the cache lookup, or cache-hit handling) was counted by the
  in-memory tracker but persisted with `is_error = 0`, so `mms stats` and every
  other reader of the metrics database treated it as a successful call. These
  `lock_timeout` and `internal_error` rows now persist `is_error = 1`. Rows recorded
  before this fix keep `is_error = 0`; they are not rewritten.
  **Behavior change**: see the upgrade notes above.
- **Responses that quote the progressive footer are cached** (#1054, #1046) — the cache
  store skipped any response whose text contained `\n---\n[progressive: chars=`,
  so an upstream result quoting STM's own progressive output (documentation, logs,
  earlier transcripts) was never cached. A progressive response now counts as
  carrying a transient key in two cases: this proxy minted the key (recorded where
  it is minted, on the PROGRESSIVE path and the ratio-guard progressive fallback), or
  the text has the footer together with its `stm_proxy_read_more(key="…")` call,
  which is how a continuation from another STM proxy upstream still stays out of the
  cache. The startup purge of legacy transient-key rows uses the same pair, so it no
  longer deletes a cached quotation on restart. Text that reproduces a complete
  footer, key call included, is still not cached. SELECTIVE/HYBRID TOCs are detected
  by their `"selection_key"` + `"ttl_seconds_remaining"` field pair as before, and a
  single-chunk progressive passthrough stays cacheable. An older build sharing the
  cache database still deletes quotation rows whenever it starts.
  **Behavior change**: see the upgrade notes above.

## [0.5.2] — 2026-09-15

### Upgrade notes

- **`MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true` advertises one tool,
  `stm_admin`, instead of eight** (#1032). The eight observability and admin tools
  (`stm_proxy_stats`, `stm_proxy_health`, `stm_proxy_cache_clear`,
  `stm_surfacing_stats`, `stm_selection_stats`, `stm_compression_stats`,
  `stm_progressive_stats`, `stm_tuning_recommendations`) are no longer MCP
  tools. Call them as `stm_admin(action="proxy_stats")`, passing arguments as
  `params`. A client `disabled_tools` list that named them should name
  `stm_admin`. With the flag unset the tool count stays at five; one description
  grows by 16 characters.
- **CLI text that named the old tools changed** (#1032).
  - The `mms health` hint now reads `8 observability actions hidden; set
    MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true to advertise the stm_admin
    tool`. The `obs_tools_hidden` and `obs_tools_hint` JSON keys are unchanged.
  - The `data_source` value in `mms stats --json`, and its `Data` line, now end
    `via the stm_admin MCP tool (action proxy_stats)` instead of `via the
    stm_proxy_stats MCP tool`. The key is unchanged. A script that matched the old
    string needs updating.
- **An empty cache-clear filter is a filter** (#1035). `proxy_cache_clear` with
  `server=""` or `tool=""`, and no other non-empty filter, used to flush the whole
  response cache and the in-memory surfacing results. It now deletes only rows with
  that literal empty name, which normally means none.

### Changed

- **Observability tools collapse into one `stm_admin` dispatcher** (#1032) — with the
  flag on, an eager-loading client paid for eight rarely called tool schemas on
  every request: 4,954 characters of description and schema. `stm_admin` costs
  720, so the flag-on surface drops from 13 tools and 10,640 characters to 6
  tools and 6,422. The default five tools grow by 16 characters, because
  `stm_compression_feedback` now points at the new action by name.
  `stm_admin(action="help")` lists the actions and their parameters, and
  `params={"action": "<name>"}` returns one action's full documentation.
  Arguments go through the same SDK argument model the individual tools used,
  so coercion is unchanged: `"null"` still becomes `None` for an optional
  string, and `"10"` still becomes `10`. When the dispatcher refuses the
  arguments, the result is a tool error with `isError` set, as an SDK
  validation failure did before. An action's own messages, such as a bad
  `since` timestamp, are still returned as text, as they were. The
  dispatcher is stricter in one way: an unknown key is refused instead of
  silently dropped, both inside `params` and at the top level, where a
  misspelled `param` would otherwise run `proxy_cache_clear` unfiltered and
  clear every cache. The advertised schema says so with
  `additionalProperties: false`. A value of the wrong type inside `params` is
  refused with the parameter name and error type, never the value. The spans
  the functions emit keep their names. Text that pointed at the old tools now names
  `stm_admin`: the `mms health` hint, the `mms stats` data source, `mms tune --help`,
  and two surfacing log warnings.
  **Behavior change**: see the upgrade notes above.

### Fixed

- **An empty `server` or `tool` filter no longer clears every cache** (#1035) —
  `proxy_cache_clear` checked for a filter by truthiness. A call such as
  `stm_admin(action="proxy_cache_clear", params={"server": ""})` therefore took the
  unfiltered path and flushed the whole response cache along with the in-memory
  surfacing results. The response cache's own `clear` already treated `""` as a
  filter. The action now applies the same `is not None` test. An empty string is
  therefore a literal filter: it deletes only response-cache rows whose server or
  tool is empty, which normally means none, and it never touches the surfacing
  cache. With the response cache disabled, the reply is `Cache not enabled` instead
  of a surfacing flush. Through `stm_admin`, `"null"` still coerces to `None` and
  still means no filter. The defect dates from #539. One reply changes wording where
  nothing else did: a call with one empty and one non-empty filter, which already
  deleted only matching rows, now reports both, e.g. `Cleared 0 cache entries for /t.`
  instead of `… for tool 't'.` **Behavior change**: see the upgrade notes above.

## [0.5.1] — 2026-09-13

### Upgrade notes

- **A fifth model-facing tool is advertised by default** (#1014; merged in
  #1025, #1029). `stm_proxy_describe_tool` joins the default tool list, so
  every client pays its schema on each `tools/list`.
- **Truncated or schema-stripped descriptions spend 32 characters on a
  recovery hint** (#1014; merged in #1025). The advertised text changes, and
  so does what query-aware tool ranking scores; with
  `strip_schema_descriptions` enabled this reaches short descriptions too.
  `mms doctor` reports the new requirement and any hint that did not fit.
- **Credential-shaped text past the cap of a `description_override` now
  counts** (#1014; merged in #1025). Under `strict` the tool is withheld, so
  a tool that was in the picker before can be gone; under `review` it stays
  advertised with the configured risk penalty. Remove the text from the
  override to restore it.
- **`tools/list_changed` fires for changes `tools/list` does not show**
  (#1014; merged in #1025). An upstream change confined to a description tail
  past the cap, or to a stripped schema description, now re-registers the
  tool.
- **Refused surfacing ratings get a message per reason** (#1023; merged in
  #1024). `stm_surfacing_feedback` now names a wrong `memory_id`, an unreadable
  stored memory list, or a closed store instead of saying the event was not
  found. Python callers of
  `FeedbackStore.record_feedback` get `FeedbackRejection | None` instead of
  `bool`: success is now falsy.

### Added

- Full metadata recovery for advertised tools (#1014, #1026, #1027; merged in
  #1025, #1029):
  `stm_proxy_describe_tool` reads complete registered sources through bounded,
  generation-pinned pages. `part` selects effective instructions, restored
  input schema, or explicitly opted-in upstream instructions. Every MCP result
  stays within 16,384 UTF-8 bytes including text/structured duplication and
  metadata; `offset`, `limit`, and `generation` allow lossless continuation.
  Calls with only `name` return description text; request
  `part="input_schema"` separately and concatenate its pages before parsing
  JSON. If metadata changes mid-read, discard accumulated pages and restart at
  offset 0 without a `generation`. The tool never executes upstream tools or
  runs the response pipeline. **Behavior change**: it is model-facing by
  default, so the default tool list grows from four tools to five.
- Optional global `recover_upstream_description` (default `false`) lets recovery
  also return the text a `description_override` replaced (#1014; merged in
  #1025). Off by default because an override decides what the model is told,
  and one legitimate use is neutralizing a misleading or hostile upstream
  description.
- Optional global `host_description_cap` (default `null`, minimum 32) bounds
  the complete advertised description together with existing server/global
  limits (#1014; merged in #1025). Restart to apply. Truncated descriptions and
  stripped schemas carry a recovery hint when it fits; compression hints retain
  priority. Doctor uses the same arithmetic and reports dropped recovery hints.
  Full override text now participates in the existing exposure credential scan,
  including its tail.

### Changed

- Advertised descriptions that are truncated, or whose schema descriptions are
  stripped, now spend 32 characters of their budget on the recovery hint
  whenever that hint fits — at a budget too small to carry it whole it is
  dropped instead, and `mms doctor` reports the loss (#1014; merged in #1025).
  With `strip_schema_descriptions` enabled this shifts every affected
  description, not only long ones; `stm_proxy_describe_tool` carries what the
  hint displaces, and `mms doctor` reports the new requirement.
  **Behavior change**: the advertised description text differs for every
  affected tool, and query-aware tool ranking scores that text.
- A `description_override` is now scanned for credential-shaped text in full,
  including the part past the advertised cap (#1014; merged in #1025).
  Previously only the part of the override that fit was scanned.
  **Behavior change**: under the `strict` exposure profile such a tool is now
  withheld; under `review` it stays advertised with the configured risk
  penalty.
- An upstream catalogue change that alters only recoverable metadata — a
  description tail past the cap, or a nested schema description under
  `strip_schema_descriptions` — now re-registers the tool and emits
  `tools/list_changed`, though `tools/list` itself is unchanged (#1014; merged
  in #1025). This is what keeps recovery from serving a stale generation.
  **Behavior change**: clients see list-changed notifications they did not
  see before.

### Fixed

- A refused surfacing rating no longer reports the surfacing event as missing
  when the event exists and only `memory_id` was wrong (#1023; merged in #1024).
  The store's `record_feedback` folded every refusal into one `False`, and the
  tracker rendered all of them as `Error: surfacing event '<id>' not found` — so an
  agent that mistyped a `memory_id` was told the handle it had just been given
  no longer existed, which is a reason to stop rating rather than to retry. The
  store now returns a `FeedbackRejection` reason (or `None` on success) and the
  tracker renders one message per reason, identifying the offending argument
  where there is one. `record_feedback_batch` renders per entry and inherits
  the fix. **Behavior change**: `FeedbackStore.record_feedback`'s return type
  changes from `bool` to `FeedbackRejection | None`, which inverts the
  truthiness of the old contract — success is now falsy. The sole production
  consumer did read it as a boolean (`if not ok`) and was updated to test the
  rejection explicitly. Seven assertions on this call were updated for the new
  contract — four written as truthiness checks, which the inversion would have
  turned into loud failures rather than silent passes, and three boolean
  identity checks that now name the specific rejection. The MCP-facing
  `stm_surfacing_feedback` reply text is unchanged for success and for a
  genuinely absent event.

## [0.5.0] — 2026-09-10

### Upgrade notes

- **Advertised tool descriptions get much longer by default** (#1015; merged
  in #1017, #1019). The `max_description_chars` default moves from `200` to
  `4000` at both the global and the per-server level, so a client that pays for
  every advertised character on every request sees a larger tool list, and
  query-aware tool ranking scores more text. The old default reserved the
  `[proxied] ` prefix out of 200 and truncated most of the descriptions sampled
  in #1015. Set a real budget
  explicitly if you were relying on the old one; the effective budget is
  `min(server, global)`, so a config that sets only one level can still move.
  `mms doctor` gained a `description budget: <server>` advisory that reports how
  many descriptions exceed the budget and the smallest cap that carries them all.

- **A description that does not fit is cut differently, and can now end in an
  ellipsis** (#1016; merged in #1018). The sentence-boundary retreat is floored
  at 90% of the budget: a description whose last sentence separator inside the
  cap sits further back than that is now cut at a word boundary and marked with
  an ellipsis, rather than shortened silently to wherever that separator fell. In
  practice this is text whose tail is a bullet list or a code block. The
  boundary is also chosen by position now rather than by the order terminators
  are checked in.

- **Surfacing injects memories it previously filtered out** (#875; merged in
  #1011). The `surfacing.min_score` default moves from `0.03` to `0.017`,
  placed at the "found by both retrieval legs" boundary of Core's baseline RRF
  fusion. If you
  run off that baseline — a different `rrf_k`, weights other than `[1.0, 1.0]`,
  different candidate limits, a rescue leg, or Core's decay/boost stages — pin
  `context_tools.<tool>.min_score` instead of relying on the default; under the
  `compact` result format the agreement reading does not hold at all.
  `mms doctor` now reports the configured agreement interval, and a safe pin
  when the configured profile supports one (#1012; merged in #1013).

- **Exited surfacing daemon children are reaped while their host lives**
  (#1008). Detached children no longer linger as zombies, and a reaped pid stops
  being spared by the leaked-child sweep; running shared daemons still outlive
  their launching host. `mms daemon start` now reports a spawn that failed
  outright with its cause instead of retrying it for the whole readiness window.

### Added

- Pushing a `v*` tag now creates the GitHub Release from the tag workflow
  (#1007). The Release object had been forgotten by hand three times (v0.1.3,
  v0.2.0, v0.4.0) while the tag and the PyPI upload went out fine, leaving
  `gh release list` showing an older release as Latest — for ten days after
  v0.2.0. **Behavior change**: none external; the installed package is
  unaffected, and what changes is what appears on the repository's releases
  page after a tag push.

- `mms doctor` adds a `description budget: <server>` advisory (#1015): per
  upstream, how many discovered descriptions exceed the `max_description_chars`
  budget and by how much, the smallest cap that would carry every description
  and its convention suffix whole, whether that suffix fits today, and which
  levels sit below the recommended number — the budget is `min(server, global)`,
  so raising one level alone stops at the other. Counts cover discovered tools
  minus config-hidden ones; exposure filtering can withhold more, and the
  reported excess is the amount over the budget, which a boundary retreat can
  exceed. WARN or PASS only, so WARN-only runs still exit 0. It is computed from the config file, so it
  describes what the next start would advertise rather than what a running
  proxy holds, it carries counts and lengths but never description text, and
  it is distinct from any cap the client's host applies to a description STM
  did send (#1014). The advertisement's source and budget rules now live in
  `proxy.tool_metadata` (`advertised_source_text`, `DescriptionBudget`,
  `compose_description`), shared by the proxy and the check so the advice
  cannot drift from what is advertised.

- `mms doctor` reports configured RRF agreement intervals and safe per-tool
  score-pin suggestions from Core's additive fusion settings (#1012; Core
  #2377). The check handles asymmetric/request-expanded candidate limits and
  both raw and four-decimal scores. Unsupported profiles, single-leg retrieval,
  compact/reranked scores, and impossible intervals warn without inventing a
  pin. This is configuration advice only: it performs no search or writes and
  leaves filtering, auto-tuning, cache behavior, and WARN-only exit codes intact.

### Changed

- **Default `max_description_chars` `200` → `4000` at both the global and the
  per-server level** (#1015). The old default left 190 characters for upstream
  text once the `[proxied] ` prefix is reserved, which truncated most of the
  tool descriptions sampled in #1015 — in the worst case removing a tool's
  entire usage section. The new value is a sanity bound against a pathological
  upstream rather than a token budget; #1015 carries the measurements and the
  argument, and `DEFAULT_DESCRIPTION_CHARS` points at it. Set a real budget
  explicitly when the client pays for every advertised character on every
  request.

  **Behavior change**: advertised descriptions grow, so such a client sees a
  larger tool list and query-aware tool ranking scores more text. A field set
  explicitly keeps its value, but the effective budget is `min(server, global)`,
  so a config that sets only one level can change: an explicit global `1000`
  beside an omitted per-server value goes from `200` to `1000`, while an
  explicit `100` stays `100` — it was already the smaller operand.

  The convention suffix rides at the end of the advertisement, so a description
  long enough that a truncating client cuts before the suffix leaves that client
  naming no follow-up tool. Servers that advertise a suffix (`selective`,
  `progressive`, `hybrid` with a TOC tail) and proxy long descriptions should
  set an explicit cap — see
  [Advertised tool descriptions](docs/reference/proxy-config.md#advertised-tool-descriptions).

  The floor stays at `32` and the cap still applies: this raises the default, it
  does not remove the bound.

- **A sentence-boundary cut of a tool description must now keep at least 90% of
  the budget** (#1016). **Behavior change**: a proxied description whose last
  sentence separator sits further back than that is cut at a word boundary and
  marked with an ellipsis, instead of being shortened silently to wherever that
  separator happened to fall. The advertised text changes for a description that
  exceeds its cap and whose last sentence boundary inside that cap keeps less
  than 90% of it — in practice text whose tail is a bullet list or a code block,
  where the search walked back past the whole block. It does not change for a
  description that fits, that carries no sentence separator at all (already the
  word-boundary path), or whose last boundary already sat inside the top 10%.

  The old rule accepted a boundary anywhere past a third of the budget, so a
  configured cap meant "somewhere between a third of this and this", decided by
  the source text. Measured against the nine core tool descriptions published in
  `memtomem` 0.5.0, worst-case retention at a 200-character cap rises from 35% to
  96%, and no description at any measured cap now keeps less than 90%:

  | cap | descriptions cut | worst before | worst after |
  |---|---|---|---|
  | 200 | 8 | 35% | 96% |
  | 400 | 6 | 82% | 90% |
  | 800 | 3 | 79% | 90% |
  | 1200 | 2 | 78% | 91% |
  | 2038 | 2 | 59% | 94% |

  The boundary is now also chosen by position rather than by the order the
  terminators are checked in, which is a second, consequent change: at a
  2038-character cap `mem_add` was cut at 1207 characters by a `". "` the old
  loop tested first, where a later separator sat at 1934.

  Known residual, and the open half of the issue: a sentence cut still appends
  nothing, so it reads as a finished description. The floor bounds how much of
  the *budget* it may discard, not how much text lies beyond the cap. Whether
  that cut should carry an ellipsis too is left open in #1016.

- **Default `surfacing.min_score` `0.03` → `0.017`, drawn on the RRF scale**
  (#875). **Behavior change**: surfacing injects memories it previously
  filtered out. On Core's baseline fusion — `rrf_k=60`, `rrf_weights=[1.0,
  1.0]`, two legs of at most 50 candidates, `score = sum(w / (k + rank))`
  added without normalization — the new
  default is the "found by both retrieval legs" boundary: a single-leg hit
  tops out at `1/61 ≈ 0.0164`, while the deepest possible two-leg agreement
  still scores `2/110 ≈ 0.0182`. The old `0.03` additionally demanded a
  shallow rank in at least one leg (`1/(60+r1) + 1/(60+r2) >= 0.03`), which
  is why a correctly configured hybrid Core kept recording
  `score_ceiling_below_min` diagnostics.

  The previous value came from the #329 fixture sweep, run over a synthetic
  distribution containing scores above the baseline RRF maximum (seeds up to
  `0.065`, against a maximum of `0.0328`), so it was never an RRF calibration
  despite the docstrings saying so. Those claims are corrected.

  Scope: this is a default *preference for agreement under the baseline*, not
  a universal RRF invariant. A different `rrf_k`, `rrf_weights` other than
  `[1.0, 1.0]` (`[0.5, 0.5]` is equally weighted too and halves every score),
  different candidate limits, a rescue leg, or Core's decay/boost stages move
  the boundary while keeping the `rrf` label — pin
  `context_tools.<tool>.min_score` when running off the baseline. Two healthy
  legs can also return disjoint candidates, so a below-floor ceiling is not
  by itself proof that a leg is broken; the `score_ceiling_below_min` guidance
  in the engine warning, `mms stats`, `mms doctor`, `docs/surfacing.md` and the
  operations guide now lists possible causes instead of naming one. Under the `compact`
  result format the agreement reading does not hold at all: Core renders
  scores to two decimals, so a single-leg `0.0164` arrives as `0.02` and
  passes the floor. `structured` remains the default for that reason.

  Not changed: the auto-tune bounds (`0.005` / `0.05`) and increment, the
  scale gate, the diagnostics themselves, and the relevance-bucket formula
  (its `[min_score, 1.0]` band shifts with the default, but baseline RRF
  results stay in the `[weak]` bucket either way).

### Fixed

- Reap exited surfacing daemon children while their MCP host remains alive (#1008).
  **Behavior change**: exited detached children no longer linger as zombies;
  running shared daemons still outlive their launching host, and the pid stops
  being spared by the leaked-child sweep once it has been reaped. `mms daemon
  start` now reports a spawn that failed outright (no thread, no fork) with its
  cause, instead of retrying it for the whole readiness window and then pointing
  at a daemon log that was never written.

## [0.4.0] — 2026-09-06

### Upgrade notes

- **Proxied tools can look different in your client's picker, and `strict` can
  withhold more of them** (#895, #922). A tool whose upstream sets a top-level
  `title` now displays as `[{server}] {title}` instead of its prefixed name, and
  its `icons` reach the client. A tool that supplies no description now
  advertises its own prefixed name rather than a bare `[proxied] ` prefix. Under
  the `strict` exposure profile, a tool whose title or icon URL is
  credential-shaped is withheld (`sensitive_metadata`); under `review` it is
  demoted. If a tool disappears from your picker after upgrading, check its
  upstream metadata against the credential scan before assuming a regression.

- **Two config values that used to load now fail validation at load** (#977,
  #929). `+inf` as `chars_per_token` at any of the three levels, and a
  `max_result_tokens` above the signed-64-bit ceiling, are refused at load
  instead of loading and then failing the calls that used them. Separately, a
  per-tool `chars_per_token` now applies to a token budget inherited from the
  server, so a deployment that sets both sees that tool's resolved char budget
  re-scaled (a server at 400 tokens x 2.5 with a tool ratio of 4.0 moves from
  1000 to 1600 chars).

- **`mms prune` and `mms add --from-clients` now compare identity, not just
  name** (#981, #983, #984, #955). A prune no longer removes a source
  entry whose `env` or `headers` diverge from the STM upstream — divergence in a
  second client is reported as a conflict, in the first by name. A prune that
  previously removed a same-name entry from a second client now removes only the
  sources that hold the same server and says which ones it left. Cursor's MCP
  configs are now scanned, so `--all` adopts more servers than before on a
  machine that has them; Cursor entries are reported but never written.

- **The daemon runs several LTM operations at once, and its telemetry says so**
  (#874, #994). Set `daemon.max_concurrent_ltm_ops` to `1` to restore the older
  serialized daemon — that is the only value that does, since a core with no
  parallel capacity degrades the same way at `2` as at `4`. `mms daemon status`
  reports `queue.in_flight` above 1 and gains `queue.concurrency`. Latency
  classification changed with it: how a call ended now outranks whether the LTM
  was warm, so a request that connected, searched and then failed is filed as
  the failure it was rather than in `cold_samples`.

- **Durable surfacing telemetry no longer lands before the response** (#996).
  Fault counters, diagnostics and retention sweeps are queued when their branch
  runs and land whenever the FIFO worker gets to them. A request cancelled by
  its deadline mid-write still lands its event row, so a shed request can leave
  a row for a manifest its client never received. Reads of `stm_surfacing_stats`
  immediately after a call may not see the row yet.

- **`max_upstream_bytes` is enforced on the inbound envelope, and the embedding
  scorer falls back further** (issue #957, #873). The cap measures the decoded
  message's compact serialization, which is what `docs/configuration.md` has
  always described; a result that serializes larger than the envelope that
  carried it is no longer rejected on that parsed size. And an embedding
  provider that returns a different number of vectors than it was given inputs
  now falls back to BM25 for that call.

### Added

- **The advertisement forwards an upstream tool's top-level `title` and its
  `icons`** (#895). MCP models a tool's display name in two places — the
  top-level `Tool.title` (`BaseMetadata`, revision 2025-06-18) and
  `annotations.title` — and its icon list in `Tool.icons` (SEP-973, revision
  2025-11-25). The proxy carried only `annotations.title`, so a picker showing
  an upstream that populates the top-level field rendered the bare prefixed
  name (`playwright__browser_close`) and no icon. Both now reach the client.
  The `[{server}]` attribution tag applies to the top-level title too, not
  only to `annotations.title`: MCP ranks the top-level field ABOVE the
  annotation for display, so tagging one and not the other would have put the
  unattributed picker label back for every tool that sets both. Icons are
  forwarded verbatim — they carry no prose to budget, and their `src` is a URL
  the client resolves itself. A tool whose upstream sets neither produces
  exactly the previous registration call. Both fields join the advertisement
  credential scan in the same change (#894/#930): a credential in a title
  reaches the client's context on every `tools/list` exactly as one in a
  description does, and an icon `src` can carry one in a query string or a
  `data:` payload. The title is scanned in the tagged form registration sends,
  so a tool that set no title is still not rejected for a credential-shaped
  server name. `Tool.execution` remains deliberately unforwarded (#892) — the
  proxy's call path is synchronous-only.

  **Behavior change**: a proxied tool whose upstream sets a top-level `title`
  now displays as `[{server}] {title}` in MCP pickers instead of its prefixed
  name, and its icons appear where a client renders them. Under the `strict`
  exposure profile, a tool with a credential-shaped title or icon URL is now
  withheld (`sensitive_metadata`) rather than advertised; under `review` it is
  demoted.

- **The embedding relevance scorer now holds a bounded cache of the embeddings
  it has already fetched** (#873), sized by the new
  `relevance_scorer.embedding_cache_size` (default `256`, `0` disables it).
  Section texts are derived deterministically from an upstream response and
  truncated, so the same ones recur across calls while only the query rotates,
  and each pass re-sent all of them in a request costing up to
  `embedding_timeout` on a cold or slow backend. A request now carries only the
  texts not already held, and a pass whose texts are all held issues none. The
  cache lives on the scorer instance, so a `relevance_scorer` edit discards it
  along with the scorer it rebuilds — except on the SELECTIVE and HYBRID paths,
  which share a compressor that holds the scorer it was built with until a
  `selective` edit rebuilds it, the pre-existing hot-reload boundary that
  behaviour has always had. Only query-aware compression under the `embedding`
  scorer is affected: BM25 never made a request, and the tool ranker is
  BM25-only by design (its scores have to be reproducible for offline replay).
  **Behavior change**: an embedding provider that returns a different number of
  vectors than it was given inputs now falls back to BM25 for that call instead
  of scoring against a reply whose positional correspondence is already lost.
  That check runs whether or not the cache is enabled.

### Changed

- **An upstream tool that supplies no description now advertises its own
  prefixed name** (#922, issue #896). The description a client receives is
  assembled, not copied, and the assembly had no floor of meaning: an upstream
  that set no description contributed no text at any cap, so what arrived was
  the bare `[proxied] ` prefix, or — where a convention suffix fitted —
  `[proxied]  | TOC response: use stm_proxy_select_chunks`, with a doubled
  space and no statement of what the tool does. The `32` floor on
  `max_description_chars` bounds that string from above and could never
  establish one from below. The prefixed name (`[proxied] fs__read_file`) is
  the only text the proxy holds that says something true about the tool without
  inventing a claim, and it is the name the client would have to call anyway.
  It is budgeted like any other source text: the convention suffix still takes
  its share of the cap first, and what is left of the name is truncated on the
  same path upstream text takes.

  **Behavior change**: three client-visible shapes change. A tool with no
  description (or an explicitly blank `description_override`) is advertised
  with its prefixed name instead of nothing. Whitespace-only source text now
  counts as empty and takes that fallback, and surrounding whitespace is
  stripped from source text that survives. Where a suffix is advertised with no
  body beside it, the suffix's leading space is dropped, since the prefix
  already ends in one — the doubled-space shape is gone. The tool-relevance
  ranker (#466) scores the advertised description, so tools that previously
  carried none now carry their name there as well as in the ranker's heading
  field; the ranking is telemetry input only and gates nothing.

- **The daemon runs several LTM operations at once instead of one** (#874).
  Every surfacing and raw-LTM request used to pass through a single
  serialization lock, so a burst of tool calls -- the ordinary shape of a
  coding session -- queued behind each other while each one's client deadline
  kept running. The daemon re-reads the remaining budget after the wait, and
  the floor for starting a round trip is only 0.25s, so a request that waited
  most of its 2.5s still called the engine, timed out, and counted toward the
  circuit breaker; once that opened, every following call was refused before
  the relevance gate. That is the shape of this repo's own fault data, where
  `circuit_open` outnumbers `error_timeout` roughly 3:2 across the burst days.
  Up to `daemon.max_concurrent_ltm_ops` (default 4) requests now hold the LTM
  session at once, and the deadline still covers the wait for a slot, so a
  request whose client has already given up is shed without starting a round
  trip nobody will read. Measured against a stand-in LTM taking 0.3s per
  search, a burst of eight distinct reads goes from 2.1s with one timed-out
  tail call to 0.61s with none, and the daemon's own timeout recommendation
  drops from 3.5s to 1.5s.

  The lock's stated reason -- that stdio framing is unsafe under interleaved
  calls -- was not true. The MCP SDK correlates concurrent requests by
  JSON-RPC id behind a single writer task, and STM's own LTM adapter already
  documents that `call_tool` is task-agnostic and marshals only lifecycle
  operations through its owner task. The real bound is what the LTM child can
  serve in parallel.

  A closed connection is now recognized as one. The SDK reports a dead peer as
  `MCPError(CONNECTION_CLOSED)`, which inherits from `Exception` rather than
  `OSError`, so the adapter's transport classification never matched it: every
  call site fell through to its generic handler, returned `call_error`, and
  left the dead session in place. A daemon whose LTM child died served
  `call_error` until it was restarted -- verified against `main`, so this is
  older than #874, but the concurrency work depends on the error path being the
  one that heals. `_rpc` now translates that one code, and only that code:
  every other `MCPError` is the peer answering.

  The negotiated result format and the compose schema are read once per RPC
  rather than after it. A reconnect renegotiates both, and reconnects can now
  overlap an in-flight call, so a reply requested as structured could be parsed
  as compact -- a parse error on a good answer.

  Cancelling one LTM call no longer retires the shared MCP session. That rule
  came from #290, when a cancelled request was assumed to leave the stdio
  stream half-read; under the `mcp>=2.0` floor the dispatcher sends the peer a
  courtesy `cancelled` notification and drops only that request's waiter. While
  surfacing was serialized the rule was merely unnecessary — with concurrent
  calls it is harmful, because the next arrival's reconnect closes the
  transport under sibling RPCs and fails them with "Connection closed". A
  session that really is broken still heals: every RPC call site marks the
  generation dirty on a transport *error*, which is the signal that means it.

  **Behavior change**: set `daemon.max_concurrent_ltm_ops` to `1` for the
  older serialized daemon; that is the only value that restores it, since a
  core with no parallel capacity degrades the same way at `2` as at `4`.
  `mms daemon status` reports `queue.in_flight` above 1 now that it counts
  operations rather than a lock's state, and gains `queue.concurrency`
  alongside it.

- **The daemon reads a surfacing request's own outcome from a per-call ledger
  instead of a global counter delta** (#874). `_run_admitted` decided whether
  to file a latency sample, and whether that sample was a timeout, by
  comparing the engine's process-global `__total__` counters before and after
  the call. That is only correct while exactly one surfacing call can be in
  flight -- which is what the daemon's single serialization lock guarantees
  today, and what the lock exists to be relieved of. `attribute_call()` opens a
  `CallLedger` for one request instead: `record_skip` / `record_outcome`
  append to whichever ledger is open in the recording context, so the work a
  call spawns (the engine's own timeout task) is attributed to it and a call
  that merely overlapped is not. The retrieval-sample filter moves out of the
  daemon into `RETRIEVAL_SKIP_REASONS` / `RETRIEVAL_OUTCOMES`, beside the sets
  the stats verdict already uses; it stays narrower than those on purpose,
  since a cache-decided terminal is not a measurement of a search and a refusal
  to attempt one (`circuit_open`, `ltm_draining`) is not a sample at all.
  **Behavior change**: none. The serialization lock is unchanged here; this is
  the prerequisite for removing it.

- **Client-config discovery returns a typed candidate record, and its readers
  consume the identity facts the scan established** (#987). The scan used to
  hand back bare dicts, so which of `raw`, the normalized entry and the
  transport a reader consulted -- and how it combined them -- was decided
  separately at each of the ~22 places that read one. Three consecutive
  defects came out of that in #984, each introduced by the fix for the
  previous one, and the last of them deleted host entries on the path that
  matches by bare name. `_DiscoveredCandidate` now carries the verbatim host
  entry, the source spec, the structured source reference and the answer to
  "which connection blocks can identity not read", derived once when the entry
  is scanned. `mms prune`, `mms add --from-clients`, `mms init` and the
  discovery dedup read that answer instead of recomputing it; the repo-local
  trust marker and the duplicate/conflict split come off the same record. A
  candidate whose entry cannot name a transport is refused at construction
  rather than defaulted, which is the shape that made an HTTP entry's broken
  `headers` read as inert. **Behavior change**: none external. Two internal
  fallbacks are gone with the shapes that needed them: an import always writes
  its `origin` provenance block, and a prune always appends its backup row
  before deleting -- previously a candidate carrying no verbatim entry pruned
  with no backup at all. Real discovery has always supplied both.

- **A successful tool result is no longer byte-measured a second time** when the
  wire check already measured its envelope (issue #957). `BoundedReadStream`
  reports what it measured back to the call that is waiting for that response,
  correlated by JSON-RPC request id, so the skip is granted per response rather
  than inferred from the connection: a session the proxy did not wrap, a reply
  that never arrived, and each retry attempt in turn are all still measured.
  **Behavior change**: `max_upstream_bytes` is enforced on the inbound envelope,
  which is what `docs/configuration.md` has always described. A result that
  serializes larger than the envelope that carried it — validation fills in
  defaults the wire may omit, including a content block's `type` discriminator —
  is no longer rejected on that parsed size. The config field's docstring said
  "per-message and complete-result"; it now matches the docs and the code, and
  both now state what the cap actually measures: the decoded message's compact
  JSON size at the transport boundary, not raw bytes off the socket, so
  whitespace an upstream padded its JSON with has never counted against it.

- **Inbound MCP size accounting no longer hops to a thread for every message**
  (issue #956). `BoundedReadStream` measures each inbound envelope against
  `max_upstream_bytes`, and it does so from the dispatcher's only read loop —
  where an unconditional `asyncio.to_thread` cost more than the measurement and
  queued every arriving message behind unrelated work in the shared default
  executor, including the proxy's own `compress()`. Accounting now runs on the
  loop thread under a 64 KiB budget, which covers progress notifications,
  `list_changed` and small tool results; only a payload that outgrows that
  budget is re-measured, on the sizer's own single-worker executor rather than
  the shared pool. Routing between the two walks a pydantic message field by
  field instead of dumping it, so a large response never materializes its dump
  on the event loop, and a model whose serialized form the walk cannot predict
  (a custom serializer, a computed field, extras) is routed off-loop rather
  than trusted. **Behavior change**: none external.

### Fixed

- **A cancelled surfacing gives back the rate-limit slot it never spent**
  (#1000). `RelevanceGate.should_surface` claims a slot eagerly so concurrent
  callers see the budget consumption immediately, and hands back a token that
  every exit starting no LTM work returns — a cache hit, an `ltm_draining`
  refusal, a window already consumed by pre-work. A cancellation returned
  nothing: it propagates deliberately unbooked (charging the breaker for a
  call this engine did not start would open it on a healthy LTM, #720), and
  nothing covered the claim on the way out. A call cancelled after the gate
  passed and before its first LTM request — reachable today while queued on
  the per-key stampede lock — therefore held a slot for the rest of the
  60-second window. The daemon is where it bit: it cancels surfacing requests
  whose clients have already given up, and with a low
  `max_surfacings_per_minute` a burst of shed requests could hold the whole
  cap for a minute while no search was ever issued. The per-call timer scope
  now records whether the call reached the path that issues the LTM request,
  and one `finally` in `surface()` releases the claim when it leaves without
  having done so — covering the cancellation, the existing bail-outs, and any
  await added later in that same stretch. The marker is entry to that path
  rather than a request seen on the wire: the adapter heals its session before
  the RPC, and a call cancelled in there has already spent the LTM/MCP
  resources the cap counts. Pre-existing on `main`; unrelated to the #998
  change below, which the probe for this one gave the same answer on.

- **A surfacing call queued on the per-key stampede lock no longer books its
  wait as an LTM timeout** (#998). `SurfacingEngine._do_surface` serializes
  identical concurrent queries on `_key_locks`, and that `await` used to sit
  inside the window `_run_within`'s timer covers. A follower therefore kept an
  armed timer for time it spent queued behind another call's work, and could
  raise `asyncio.TimeoutError` without ever having called the LTM — which
  `surface()` books as the dependency's fault: `error_timeout` on the
  observability counter, a durable `surfacing_faults` row, and
  `circuit_breaker.record_failure()`. Three of those open the breaker on a
  core that answered every request it was given, after which every eligible
  call is skipped for the reset window.
  The cache lookup, the key lock, and the post-lock double-check now sit
  outside the timed scope, and `_effective_timeout` is derived once the lock
  is held — the same reasoning #720 used to derive the window after the gate,
  query extraction and privacy scan, applied to the last piece of pre-work
  that was still inside it. The timer again bounds exactly what it exists to
  bound: one LTM operation — the adapter's search call, including any
  reconnect and retry it makes inside it. A follower released by the lock
  re-checks the
  cache first — a hit needs no LTM at all, and now renders even for a caller
  whose `deadline_monotonic` expired while it was queued — and otherwise gets
  a window derived at that moment: the configured ceiling for a caller that
  passed no deadline, so a search that was never sent can no longer be
  reported as one that timed out.
  Two boundaries are unchanged on purpose. A caller that *did* pass a deadline
  and whose post-lock re-check misses still books the timeout without sending
  anything: that is #720's standing decision that pre-work timeouts are booked,
  and reversing it is a separate change (#998 records the argument). And an LTM
  operation abandoned at timeout *or cancellation* no longer holds the key lock
  while it unwinds — the caller releases it as the abort propagates — so the
  next holder of that key can search while the abandoned request is still
  unwinding upstream. That is the trade this change makes deliberately: the
  alternative is the one it removes, a caller waiting out an unwind nothing
  bounds. `_MAX_ABANDONED_OPS` still bounds how many may pile up, and what
  keeps an abandoned call from writing the cache behind the new holder is that
  it stays cancelled — #290's cooperative cancellation contract, which the
  bundled adapter honours on every caller-facing path.

- **Feedback-store writes run on a worker thread instead of the event loop**
  (#996). A surfacing call that delivers memories writes a `surfacing_events`
  row and its `seen_memories` dedup rows (a cache hit writes the row only),
  and `stm_feedback.db` is shared with the proxy's
  own stores, `mms tune`'s retention purge, and any second STM process. The
  write lock is file-wide, so a write that met one of those peers spent up to
  `busy_timeout` (3 s) inside a blocking call. On the loop that froze
  everything: the other surfacing calls the daemon now admits concurrently
  (#874), and the `asyncio.timeout_at` timers that exist to shed requests
  whose clients have already given up — a latency spike came back as a wave of
  late `expired` replies. `FeedbackStore` is now thread-safe (a writer
  connection under the existing lock, a second WAL reader connection under its
  own, both re-read inside the lock so a `close` cannot race a write), and the
  engine hands its writes to a single dedicated worker: the event row, the
  dedup rows and the feedback rows are awaited there, while fault counters,
  score-scale diagnostics and the hourly retention sweeps are queued
  fire-and-forget. Measured on the new daemon test — four concurrent
  surfacings against a database an external writer holds — the loop's longest
  stall goes from 50.4 s with every write inline to under 0.15 s.

  **Behavior change**: durable telemetry is no longer guaranteed to land
  before the response — a fault counter, diagnostic or retention sweep is
  queued when its branch runs, and lands whenever the worker gets to it, which
  on an idle worker can still be before the loop returns. A request cancelled by its
  deadline mid-write still lands its event row, so a shed request can leave a
  row for a manifest its client never received. The worker is one FIFO thread,
  so an awaited write can wait behind another call's queued sweep; that wait
  has its own cap — derived from the store's SQLite lock timeout, deliberately
  not from `timeout_seconds`, so tightening the LTM budget does not turn a
  neighbour writing the database into a surfacing failure — past which the
  call delivers its memories without a feedback prompt while the write stays
  queued and lands on its own — leaving a row nobody was told about, the same
  orphan a cancelled request makes. A teardown queues the store close behind
  the writes already waiting, so those land in the ordinary case; a teardown
  that gives up waiting for its turn drops whatever is still queued rather
  than handing that wait to process exit. The surfacing
  timeout no longer covers the work after the LTM round trip returns: a
  contended store write holds the call that is making it, as it always did,
  instead of being booked as an LTM timeout that charges the circuit breaker.
  A call queued behind it on the same query key carried an armed timer and
  could book that wait as a timeout; the entry above (#998) takes the key lock
  outside the timed scope, so it no longer does.
  A rating whose write outruns the ceiling comes back as "not confirmed — do
  not re-submit" instead of a silent success, and a store closed under an
  in-flight call withdraws that call's feedback prompt rather than advertising
  an ID with no row. `FeedbackStore.close()` is queued on the same worker so a teardown waits
  behind the writes rather than on the lock one of them holds,
  multi-query reads (`get_stats` and the tuner's ratios) now answer from one
  snapshot, and
  `record_fault` / `record_diagnostic` take the observation time from the
  caller, and the fault row keeps the newer of the two timestamps rather than
  whichever wrote last, so a queued write cannot outrun the recovery that
  disproves it or drag a peer's newer observation backward. A rating refused
  before it was queued says so and asks for a retry, unlike one already in
  flight.

- **The daemon files a warm-search latency sample only for a request that
  actually issued a search RPC to the LTM** (#994). `_run_admitted` decided
  whether a surfacing request was a sample from the terminal decision the
  engine recorded (`RETRIEVAL_SKIP_REASONS` / `RETRIEVAL_OUTCOMES`, #874).
  Those sets named a *stage*, not a round trip, and two of their members are
  also recorded on paths where nothing was sent: `error_timeout` when the gate,
  query extraction and privacy scan consumed the caller's whole window (#720),
  and `ltm_unavailable` when session healing failed and the adapter answered
  `no_session`. Each still spent the caller's budget, but none of that elapsed
  time is a warm search: it is STM pre-work, queue wait, and -- when healing is
  what failed -- adapter startup, reconnect and capability negotiation. It
  landed in the series `hook.daemon_timeout_seconds` advice is derived from, so
  a stretch of failed healing inflated the recommendation with numbers about
  the wrong component.
  The adapter now marks the request's `CallLedger` at the point the RPC is
  handed to the transport (`McpClientSearchAdapter._rpc`, after healing), and
  `retrieval_attempted` reads that mark instead of inferring it; the two sets
  are gone. A surfacing call the engine handled to a terminal without reaching
  the LTM files no *duration* -- not into the percentiles and not into the
  timeout count either -- rather than into a separate duration series, since a
  non-RPC elapsed time is not a censored observation of the LTM. One that ended
  badly is still counted, without a duration, by `pre_rpc_faults` below. Two
  boundaries are deliberate. The mark is scoped to the *search* round trip, so
  the adapter's lifecycle exchanges (the version probe in `_negotiate_format`
  and the `list_tools` rerank check in `_probe_rerank_support`, which go to the
  session directly) do not mark: a connect is not a search, and marking one
  would put child-spawn and negotiation time into the very series this change
  exists to clean up. The consequence is that a request whose only LTM work was
  a start or reconnect that then failed produces **no latency sample at all**,
  not a `cold` one -- the warmth check sits inside the branch the mark gates.
  Separately, a request that expires while waiting for an admission or LTM slot
  is still filed as a timeout by the outer handler, which consults no ledger,
  because that is currently the only telemetry of daemon saturation. The
  pre-existing filter for allowlist, gate and cache-decided terminals is
  unchanged in effect.

  **The daemon counts what it no longer samples**, as `pre_rpc_faults` in the
  latency snapshot: a request that ended badly without any search RPC leaving
  the process. Two kinds, from two recorders. The engine records a fault --
  healing failed, pre-timeout work spent the window, the breaker refused the
  attempt -- and the daemon reads it off the ledger. The daemon also records
  one itself, before the engine is involved at all, when the admission queue
  and the LTM-slot wait have left too little of the client's deadline to start
  a search under; there the LTM is never touched and the cause is queue
  pressure or a client deadline too short for this daemon. Both are "the
  request produced no search", which is the question the counter answers; `mms
  daemon status` and the engine's own counters are where the two come apart. It
  is a counter, not a duration, and never enters the percentiles. Without it,
  dropping these calls would have made a daemon whose every request dies before
  its search read exactly like an unused one *in the daemon's own status*: the
  engine's fault counters live on the daemon's engine, and `stm_surfacing_stats`
  renders the MCP server process's engine instead -- a different object in a
  different process. The durable fault store is the one place the two routes
  already met, and it stays that: `mms stats` reports the engine-recorded
  faults when a feedback tracker is attached, on its own shared,
  retention-windowed scope rather than this daemon's since-start one.

  **A warm round trip that failed after the request went out is filed as an
  error rather than a success duration**, in the same change. The engine
  returns the caller's text unchanged on a dependency fault, so the daemon's
  response is `ok` and shape-identical to a healthy call that surfaced nothing
  -- and classifying from the response alone put every mid-flight connection
  drop, call error and parse failure into the percentiles that answer how long
  a *successful* search takes. `CallLedger.faulted` reads the same membership
  as the `stm_surfacing_stats` fault ratio, so an operator comparing the two
  reads one definition of "fault", and those durations now increment
  `error_samples` instead. The two populations are still not identical, by
  construction: cold-start precedence files a fault on a not-yet-warm daemon as
  `cold`, and a refusal to attempt (`circuit_open`, `ltm_draining`) is never
  marked, so neither reaches `error_samples` while both count toward the stats
  ratio. A completed search whose candidates were all filtered out
  (`no_results_score`, `no_results_dedup`, `no_results_demoted`) is healthy and
  stays a success duration; the cache-decided members of that family
  (`no_results_invalidated`, `no_results_empty_cache`) issue no RPC and were
  never samples at all.

  **Behavior change**: how the call ended now outranks whether the LTM was warm
  when classifying a latency observation. `cold` used to be decided first, so a
  request that connected, issued its search and then failed or timed out was
  filed as `cold_samples` beside the cold *successes* -- and every consumer
  reads that bucket as "still warming up", which turned a daemon failing on
  every request into one that looked like it was starting. A failure is now
  filed as the failure it was, warm or not; `cold` keeps only the calls that
  ended well, which is all it was ever protecting. Nothing moves in the
  percentiles either way: only a success files a duration.

  `mms daemon status` renders the surface-latency line on any observation
  rather than only on a successful one, and prints every counter that can turn
  it on -- `timeouts`, `errors`, `cold` and `pre_rpc_faults` -- rather than a
  line switched on by an observation it does not show. With no successful
  durations it says so instead of printing percentiles over an empty window,
  which render as `p50=0ms` and read as "instant". Gating the line on `samples`
  meant a daemon whose every search was failing printed no line at all, which
  reads exactly like a daemon nothing has used yet -- and after the
  reclassification above that is the daemon an operator most needs the command
  to describe. `--json` passes the daemon's snapshot through as before; its
  latency schema gains `pre_rpc_faults` as an additive key on both series, and
  a reader that does not know it is unaffected.

  `mms doctor` gains a `surfacing outcomes` check reading the same counters,
  independent of the timeout checks beside it. It WARNs when the surface series
  records a request that timed out, faulted after issuing a search, or never
  issued one, and reports that breakdown rather than a ratio: the failure
  counters are cumulative while `samples` is the length of a 256-wide duration
  window, so the two do not share a denominator. Requests the daemon turned
  away before admitting them (`expired`, `busy`) are outside this population --
  they are counted in the queue telemetry instead. A snapshot with no
  `pre_rpc_faults` key comes from a daemon predating this change: the check
  says so and asks for a restart rather than reading absent counters as zero,
  since such a daemon cannot report its failures and its recommendation is
  derived from durations that still include failed searches. Without it, a daemon whose LTM had died
  reported "collecting telemetry" -- the timeout check answers "is there enough
  data to size a timeout", which is a different question from "is the
  dependency working", and after the reclassification above the failures no
  longer reach the first one at all. Scoped to the daemon's own hook traffic:
  the raw and synthetic `retrieval` operations report through `ltm measurement`
  instead, and folding them in would attribute a measurement run's failures to
  surfacing that never ran.

  Found by a Codex review of #993; the fault classification, the status gap,
  the `pre_rpc_faults` counter and the doctor verdict by Codex reviews of the
  change itself.

- **A non-finite `chars_per_token` is refused at load, and a char budget whose
  conversion overflows saturates instead of failing the call** (#977). Pydantic's
  `gt=0` admits `+inf` (the gap #722 documented for the shutdown timeouts), and a
  config file can carry one without anything unusual having been typed, since
  `json.dumps` writes a bare `Infinity` and `json.loads` reads it back. Such a
  config loaded successfully and then raised `OverflowError` in budget
  resolution, on every call whose budget that ratio was selected to convert --
  naming neither the field nor the level it was written at. Rejecting non-finite input does not close the surface
  on its own, so the conversion is now total as well: two finite values whose
  product overflows, and a token budget too wide to multiply as a float at all,
  saturate at the signed-64-bit ceiling. `max_result_tokens` is bounded by that
  same ceiling, and the bound rather than the saturation is what keeps an
  enormous budget out of the system. The field had no upper bound, and a value
  past the interpreter's 4300-digit integer-to-string limit previously died in
  the conversion; making the conversion total would have moved that failure
  downstream to the response-cache fingerprint, which serializes the resolved
  budget on every call before the upstream is dispatched, and which would then
  have failed the call without the conversion being implicated at all. `ProxyConfig.effective_max_result_chars()` -- the budget every
  default-budget call runs under -- did its own multiplication and so would have
  been left open by a guard in the conversion helper alone; it now goes through
  that helper, passing the already-scaled token count so the operands associate
  exactly as they did before (grouping them the other way moves some in-range
  budgets by one character, in both directions).
  **Behavior change**: a config with `+inf` as the `chars_per_token` at any of
  the three levels, or a `max_result_tokens` above the signed-64-bit ceiling,
  now fails validation at load instead of loading and then failing the calls
  that used it. (`nan` and `-inf` were already refused by `gt=0`, since both
  compare false against zero; `+inf` is the only value whose acceptance
  changes.) And a token
  budget converting to less than one character resolves to one char rather than
  zero, which under a disabled `min_result_retention` had compressed the response
  to nothing. The model-scaled budget keeps answering its own degenerate case by
  falling back to `default_max_result_chars`, unchanged. For a config that
  still validates, every budget that previously resolved to a number between
  one character and the ceiling resolves to that same number, and
  `min_result_retention` applies afterwards exactly as it did. The exception is
  a config the new bound now rejects outright: a `max_result_tokens` above the
  ceiling paired with a ratio below 1 could resolve into that range before, and
  no longer loads at all.

- **`mms prune` no longer deletes a host entry whose transport-relevant
  connection block is not a mapping** (#984) -- `env` for stdio, `headers` for
  HTTP. Those blocks joined server identity in #983 and a registered entry
  stating an unreadable one is refused there, but the same shape in a *client*
  config is erased before identity ever sees it: normalization takes `env` /
  `headers` only when they are already mappings, so a host entry carrying
  `"env": ["DB=prod"]` became a candidate holding no env at all. Against an
  STM upstream that held none either, identity then answered "same server" --
  the erasure making the deletion look justified -- and the block survived
  only in the prune backup log, which is silent and advisory.
  That shape is now the host-side name for the state the registered side
  already refuses, and each reader answers it for itself: `mms prune` skips
  the entry, `mms add --from-clients` declines the candidate with
  `ambiguous_identity` instead of skipping it as a `duplicate_signature` it
  never established (a candidate whose *name* is already registered stays
  `already_registered`, which is checked first), discovery records a same-name
  entry in a second client as a conflict rather than folding it onto the first
  entry's prune list, and `mms init` withholds it from the servers it offers.
  That last one compares nothing -- the config it writes is new -- but it
  imports the stripped entry and then offers to delete the host entry that
  holds the block, so the candidate is withheld from its selection for the
  same reason rather than only from the comparing paths.
  Discovery also says so when it reads one, naming the field and the source
  and never the value -- an env block is where a host entry keeps its secrets,
  and the normalizer's silence was the mechanism: nothing warned, and `mms
  list` showed the imported entry as ordinary. The note is emitted once per
  entry rather than once per label, since one file can be scanned as two
  sources (running from `$HOME` makes `~/.cursor/mcp.json` both the Cursor
  user and the Cursor project source). A hand edit or a config generator can
  produce the shape; nothing here establishes what any particular client
  writes.
  Only the block the transport actually reads counts, on both operands: a
  stdio `headers` or an HTTP `env` carries no signature and separates no pair
  of servers, so refusing on one would have contradicted the comparator this
  gate defends. A transport this build does not recognize -- absent, empty, or
  a string naming none of the three -- is asked about both, since which field
  is inert is then exactly what is unknown, and the reader that would see such
  a candidate deletes on a bare name match. Discovery answers that question
  once, on the candidate, rather than leaving each reader to re-derive it --
  every one of those defects was a reader re-deriving a fact the scan had
  established. Typing the candidate record itself, so the compiler says which
  facts a candidate carries, is issue #987.

- **`env` and `headers` are part of server identity, so a registration that
  differs only there is no longer treated as the same server** (#983).
  Identity was the `(transport, command, args)` or `(transport, url)`
  signature plus a stdio `cwd`, so two registrations of the same command line
  against a different database, tenant or API token -- or the same URL with
  different authorization headers -- compared equal. `mms prune` deleted the
  source-client entry, discovery recorded a second client's differently
  configured entry as a duplicate and pruned every source holding it, and
  `mms add --from-clients` skipped the candidate as `duplicate_signature`.
  Import strips dangerous `env` keys and captures no host `cwd`, so the
  surviving entry did not carry what the deleted one held: the host entry's
  current configuration was left only in the prune backup log, which is
  silent and advisory (the `origin` capture holds the entry as it was at
  import time, not as it had since been edited). The gap reproduced with one
  client and one upstream, no duplicates involved.
  Both fields now join the signature for every reader of the rule rather than
  only the destructive one -- a comparator that means two different things is
  how the first-source guard and the second-source one drifted apart in #981.
  They are compared in the form an import produces, plus one fold of its own:
  values as strings, absent/`null`/empty as one state, and header names
  case-folded (RFC 9110) though the normalizer preserves their spelling.
  Environment names are compared case-sensitively by choice rather than by
  platform -- Windows resolves them case-insensitively, but a config is
  portable and which server it names must not depend on the machine reading
  it; the cost there is a prune that declines and an import that adopts a
  second entry, never a deletion. A difference confined to a
  `_DANGEROUS_ENV_KEYS` name is deliberately not a difference, since no
  import carries those either way and comparing them would leave a prune
  unable to collapse the dual path an import had just created; a prune can
  therefore still remove a host entry whose only divergence is such a key,
  with the verbatim entry going to the backup log as before. An `env` or
  `headers` block on a *registered* entry that is present but is not a
  mapping is a claim this build cannot read -- the CLI reads these configs
  without the validation the server applies -- so it is refused the way a
  broken `origin` is: prune skips the entry, and an import declines a
  same-command candidate with `ambiguous_identity` whether or not that
  candidate states an env of its own, since the unreadable field is exactly
  what a comparison would have to read. That widening is scoped to the field
  that is actually unreadable: an entry whose `origin` alone is broken still
  compares on `env` / `headers`, so a candidate whose connection settings
  differ is imported rather than declined -- those already prove the two are
  different servers whatever the unknown checkout is. The same shape in a *host* config is
  still dropped at import normalization and reads as an absent block, which
  is unchanged and tracked as #984.
  **Behavior change**: `mms prune` and `mms add --from-clients --prune` no
  longer remove a source entry whose `env` or `headers` diverge from the STM
  upstream; a divergence in a *second* client is reported as a conflict, and
  one in the first is reported by name (`mms prune <name>` says so; `--all`
  still says nothing for that name, the pre-existing limitation documented in
  the entry below). Import dedup gets *more* permissive in one case: a
  candidate under a different name whose command matches an existing upstream
  but whose `env`/`headers` do not is now imported as its own server instead
  of skipped, and `ambiguous_identity` correspondingly narrows. A same-name
  candidate is still declined as `already_registered`, before identity is
  consulted at all. `mms eject` now fails a same-name target entry whose
  `env`/`headers` differ at plan time with the `--force` hint, rather than
  calling it an idempotent skip and failing later at the verify step, where
  `--accept-schema-loss` could release the STM entry over a host entry that
  is a different server; and it warns "modified after import" when an STM
  `env` was edited after import, as it already did for an edited command or
  args. Header-name case is folded for identity but not by that verify step,
  which stays a deep-equality check on the raw entry.

- **A same-name entry in a second MCP client is compared to the first before
  being treated as the same server** (#981). `_discover_candidates` keyed
  discovered entries by name alone, and every prune surface acts on the
  primary source plus that name's duplicates, so a server registered under one
  name in two clients with different commands was treated as one server
  registered twice: `mms prune` and `mms add --from-clients --prune` deleted
  the losing source's unrelated entry. `mms prune` already refused exactly
  that clobber when the *first* source's entry diverged from the STM upstream,
  and `docs/cli.md` stated it as the contract; the guard simply never covered
  the later sources, which rode in on the name. A same-name entry is now
  compared to the winning one through the same identity rule -- as of this
  change the `(transport, command, args)` or `(transport, url)` signature
  plus a stdio `cwd` where both sides state one -- and only an identity match
  is recorded as a duplicate -- the same rule as the first source, so the
  same limits. (One of those limits, `env` and `headers` sitting outside
  identity, is closed by the #983 entry above, which is what that rule now
  compares.)
  A divergent entry is a third state: named in the import preview, in the
  prune preview, in the confirm prompt and in a new `conflicts` key on both
  `--json` prune surfaces, and otherwise left alone -- never planned, written,
  backed up, or recorded in the entry's `origin`. No manual edit is suggested
  for one either, unlike a Cursor row: there is nothing to remove, because
  that entry is not this server's registration. The note names the server and
  the source and stops there, rather than echoing what that server runs: it
  describes a registration the operator did not ask to act on, and a host
  command line carries credentials in its arguments and URLs.
  **Behavior change**: a prune that previously removed a same-name entry from
  a second client now removes only the sources that hold the same server, and
  says which ones it left. The import preview no longer lists a divergent
  source under "also in", which said the opposite of what those configs
  contained. Two pre-existing limitations are now documented rather than
  fixed: `mms init` filters repo-local candidates before the list is built, so
  a `.mcp.json` entry winning a contested name takes the conflict off that
  list with it, and when the first source's entry is the divergent one the
  whole name is skipped, so a matching entry in a later source is not pruned.

- **`mms add --from-clients` and `mms init` now scan Cursor's MCP configs**
  (#955). `mms add --from-clients` prints a gate message naming
  `.mcp.json / .cursor/mcp.json` as the files a checkout can contain, but its
  discovery only ever read `.mcp.json` — the message was accurate for
  `mms import`, which shares it, and overstated there. A user who read it
  reasonably concluded their project-local Cursor entries had been considered
  and acknowledged, when the command never looked at them. `~/.cursor/mcp.json`
  and the checkout's `.cursor/mcp.json` are now discovered under the same
  labels `mms import` uses, and the project one carries the repo-local marker,
  so selecting it requires `--allow-project-configs` before any probe, write or
  prune. `mms init` filters repo-local candidates out silently rather than
  printing that message, and now keys that filter on the marker rather than on
  the `.mcp.json (project)` label, which a second repo-local source would
  otherwise have walked past. **Behavior change**: both commands list Cursor
  entries they previously ignored, so a `--all` import adopts more servers than
  before on a machine that has them. Cursor entries are reported but never
  written: both prune surfaces — standalone `prune` and import-time `--prune` —
  list them as manual-only rows carrying the edit to make, never attempted,
  never counted as failures, and nothing written to the pruned-originals backup
  log for them; `eject` does not accept a `cursor-*` target. So neither can
  dispatch to the one direct-edit writer that exists and delete from Claude
  Desktop's config instead. A stdio `cwd` also joins server identity, but only
  where both sides state one. Host configs have no `cwd` field, so the checkout
  is inferred per side: a checkout-scoped source (`.mcp.json`, a Claude Code
  project slot, `.cursor/mcp.json`) contributes the checkout its config belongs
  to, and a registered upstream contributes the one recorded in its `origin`.
  A checkout-less source contributes nothing and matches any `cwd` — as does an
  entry with no `origin` block — because those servers do run from wherever the
  client starts, while an `origin` that names a checkout this build cannot
  resolve is skipped rather than pruned, and declines a same-command candidate
  on import with a new `ambiguous_identity` skip reason rather than adopting a
  second copy of a server it may already proxy. Only stdio identity has a
  checkout — an HTTP entry is its URL wherever it was registered from. Identical relative commands in two
  checkouts therefore stay distinct: `mms prune` run from the second one no
  longer removes that checkout's unrelated entry.

- **A per-tool `chars_per_token` now applies to a token budget inherited from
  its upstream server** (#929). The ratio was read only beside a per-tool
  `max_result_tokens`, so a tool that stated only its ratio ran at the server's
  — against the cascade `docs/configuration.md` and the 0.1.x entry that
  introduced the field both describe. **Behavior change**: a deployment that
  sets `chars_per_token` on a tool and `max_result_tokens` on the server sees
  that tool's resolved char budget re-scaled to the documented value (for
  example a server at 400 tokens x 2.5 with a tool ratio of 4.0 moves from 1000
  to 1600 chars). That resolved budget is the starting point a `static`-mode
  gate uses (the retention floor can still raise it) and the number `mms tune`
  reports. `unicode` mode measures the response and derives its own budget and
  `progressive` has no size gate, so their compression decisions are unchanged
  — but the resolved budget is part of the response-cache key at every mode, so
  an affected tool's cached entries are rotated once regardless. A per-tool
  `max_result_chars` with no per-tool token budget beside it still outranks the
  ratio and is unaffected.

## [0.3.0] — 2026-09-02

### Upgrade notes

- **The proxy boundary now fails closed** (#958). A tool RPC that may have
  reached an upstream is replayed only with affirmative idempotence evidence,
  and an additive access increment is never replayed after an ambiguous
  transport failure — a workload that relied on silent retries will see fewer
  of them. Project-local `.mcp.json` entries selected by
  `mms add --from-clients` now require `--allow-project-configs` before any
  probe, write or prune. Complete MCP result envelopes are capped at 40 MiB by
  `max_upstream_bytes`, and upstream URL, header and env credentials are
  redacted from client errors, logs and metrics.

- **Shutdown now really ends the process, and its children** (#910, #911,
  #913, #961, #884, #883). `SIGTERM`/`SIGINT` run the full teardown and exit
  `0` instead of dying or hanging, and a second signal exits `128 + signum` —
  where the handlers install, which is POSIX on a main-thread event loop.
  Ceilings inside the teardown are best-effort; the exit guarantee is a
  watchdog that exits 1 after a CRITICAL line on overrun, while
  `MEMTOMEM_STM_TEARDOWN_WATCHDOG_SECONDS` is non-zero (default 60) and its
  thread starts. Surviving direct children are SIGTERM'd then SIGKILL'd with
  their pids logged. `stop()` returns within its drain budget and cancels the
  survivors, refusing new background work while it runs. A background index or
  extract stage is shed past 64 in flight, and a shed auto-index records
  `index_ok=False` and `shed` instead of returning the
  `[Indexing…] · scheduled` footer. Separately, the LLM helpers' `close()`
  drain is bounded at the captured deadline plus two seconds. For a client that
  leaves without closing stdin there is a new **opt-in** backstop, off by
  default: see `MEMTOMEM_STM_PARENT_LIVENESS_POLL_SECONDS` under Added (#915).

- **More configuration now takes effect without a restart** (#962, #903, #899,
  #889). An edit to an upstream's `url`, `command`, `args` or `env` that races
  a recovery reconnect is applied instead of being dropped; `extraction` edits
  reach the extractor itself from the next lookup that observes them; Toolgraph
  verdicts are retired when the config behind them goes away, so a tool no
  longer stays withheld under a rule already relaxed. Each proxied request now
  reads one config snapshot throughout. Adding or removing a server stays
  restart-only.

- **The advertised tool surface changed shape** (#921, #925, #920, #916, #930).
  `max_description_chars` is an exact cap on the client-visible description
  rather than an approximation of it, so descriptions may be shorter than
  before. A global-only `default_compression` now advertises its convention
  suffix, matching what calls already resolved. An upstream that replaces its
  catalogue mid-session has exposure re-decided instead of ignored, and a tool
  that only runs as an async task is withheld rather than advertised unusable.
  The credential scan covers the whole advertised surface. An unexpected error
  from a policy bundle reload is mapped onto the same rejection semantics the
  documented failures use, so it degrades or fails closed by profile instead of
  aborting the server or the request (#882), and `stm_proxy_health` no longer
  reports a live bundle read as served from cache (#939).

- **`mms hook` is cheaper and can no longer report a failure to the host**
  (#881, #862, #886, #888, #864). Any escaping exception now exits 0 with the
  pass-through fallback. `metrics.max_history` becomes a **per-source** cap, so
  the table's worst case grows to the cap times the number of sources — about
  20k rows instead of 10k at the defaults — and it is approximate on the write
  path, staying within the cap plus at most 64 rows while a source is being
  written. Caps of 199 or less stay exactly enforced.

- **Operator output reads differently** (#860, #885, #945, #943, #964).
  `stm_surfacing_stats` opens with a `Verdict` line, so tooling that indexes
  that output by line number must adjust. `mms stats` warns about degraded-LTM
  faults only while an episode is open, adding a line saying surfacing has
  since completed a successful LTM round trip; a database written before the
  recovery column existed keeps the unconditional warning. `mms daemon stop`
  no longer exits 1 on a daemon that stopped correctly.

- **`mms tune` deletes aged compression-feedback rows** (#942). It now opens
  the compression-feedback store with the configured `retention_days`, where it
  previously opened it bare and kept every row forever. Rows past the retention
  the config already declares are purged, unless that value is `0`, which
  disables the purge — the same behavior the daemon has had at startup all
  along, with the same value and the same SQL. If you have been
  reading history older than `compression_feedback.retention_days` out of that
  file, raise the setting before running the command. The command only reaches
  the store when a proxy-metrics database exists and the feedback file itself
  exists; it opens no other feedback store, and `progressive_reads` is
  untouched. The proxy and the daemon are unaffected.

- **Auto-tune recommendations are computed from the rows they claim to
  measure** (#931, #935, #936, #938). A strategy pin is gated on, and measured
  from, AUTO's own calls; H3 groups by the strategy AUTO chose; a
  recommendation's confidence follows the rows its heuristic actually read; and
  no `compression` pin is recommended for a tool whose strategy is already
  fixed by `default_compression`, with budget advice measured against the
  effective budget (#927). Existing recommendations may therefore change or
  disappear. Selection telemetry now records the tool-graph's per-candidate
  facts, and a non-finite reported score is recorded as `null` rather than
  travelling into the log and the cache as a token strict JSON readers reject
  (#852).

- **Compressed output and extraction behave differently at the edges** (#949,
  #947, #863, #902). The cleaner keeps its markers out of the text entirely and
  restores fences in one pass per kind. A hung LLM extraction fails over to
  heuristic extraction after `llm_timeout_seconds`, and repeated expirations
  now open the extraction circuit breaker. Pending eviction ranks by operation
  order rather than by the clock, so a key just handed to a client is no longer
  the one discarded, its TTL starts after the scoring call rather than before
  it, and a scorer that raises leaves no orphan key (#900). Cache-eligible
  same-key misses that could previously overlap are now serialized, so fewer
  concurrent upstream calls and LTM searches run under that pattern (#946).

- **Environment overrides and `--config` resolve consistently** (#836, #838,
  #845, #846, #849, #850, #844, #897). A JSON-valued override is decoded the
  way the server decodes it, a bare `MEMTOMEM_STM_PROXY` payload is visible to
  the overlay, overriding one field of a file-declared upstream no longer
  breaks every `STMConfig()`, an untyped `--config` honors
  `MEMTOMEM_STM_PROXY__CONFIG_PATH`, and an explicit `--config` steers the
  checks that build an `STMConfig`. A bare `STMConfig()` that fails now says so
  instead of degrading silently, and override warnings name variables by
  measurement rather than inference.

- **Smaller CLI corrections** (#832, #833, #855, #857, #826).
  `"compression": "progressive"` applies its defaults when the sibling block is
  omitted, `mms doctor` flags upstream servers configured behind a disabled
  proxy, `mms selection replay` counts a malformed `rank`, `candidate_tools` or
  number instead of crashing or silently trusting it, and
  `mms add --from-clients` sizes prefix truncation from the suffix it applies.

### Added

- **Release publication now verifies the exact tag, source versions, built
  metadata, and clean-installed entry points before OIDC upload.** Both
  `vVERSION` and `test-vVERSION` releases fail closed when the checked-out
  commit is not the tag target, the tag/`pyproject.toml`/runtime versions
  differ, the wheel and sdist metadata disagree, or any of the three shipped
  commands cannot start from the clean wheel (#958). A production `vVERSION`
  upload no longer silently accepts existing files — an already-published
  version fails the job instead. The `test-vVERSION` dry-run lane keeps
  skipping them, so a re-run or a re-pushed test tag can still go green
  instead of dying on "file already exists" — publishing a changed build
  still needs a new version (#965, issue #953).

- **Required CI now names its supported interpreter lanes and enforces branch
  coverage** (#958). Tests run on Python 3.12 for Ubuntu/Windows and Python 3.13 for
  Ubuntu; the Ubuntu 3.12 lane fails below 90% branch coverage. CI and release
  jobs use the repository-tested uv 0.12.5 instead of floating on `latest`.

- **Opt-in backstop for a client that goes away without closing stdin** (#915,
  issue #914, the last of #906's four directions). #910-#913 hardened every path where
  *something* tells the server to stop — EOF, a signal, a deadline. A client
  that exits having leaked the stdin pipe's write end into a surviving
  descendant tells it nothing: no EOF, no signal, and none of that teardown is
  ever entered. That is how the incident's 57 proxies held their LTM children
  for up to eight days. The only evidence left is the process tree, so setting
  `MEMTOMEM_STM_PARENT_LIVENESS_POLL_SECONDS` (a poll interval in seconds; `30`
  is a reasonable value) starts a watcher that records `getppid()` and shuts the
  server down through the same path a signal takes when it changes. An
  end-to-end test reproduces the shape against a real server: with the feature
  off the process is still running when the 30-second budget expires.

  **Off by default**, because unlike the other three this *infers* that the
  client is gone and a wrong inference costs a live session, which is worse than
  the leak it prevents. Three things narrow it. The comparison is against the
  recorded pid, never `== 1` — a detached daemon is born reparented, and macOS
  reparents to launchd regardless. A change must survive two consecutive polls.
  And it must coincide with silence: the pipe cannot separate a leaked
  descriptor from a live client behind a wrapper shell, since somebody holds the
  write end in both, but the traffic can, so the shutdown also requires no
  inbound MCP message for `MEMTOMEM_STM_PARENT_LIVENESS_GRACE_SECONDS` (default
  900). A request inside that window defers the shutdown rather than cancelling
  it, and one still in flight vetoes on its own, so a call longer than the
  window does not read as silence. That window is also the whole decision for a
  server that was *born* reparented — a launcher that backgrounded it and exited
  before it could look leaves the reaper as the baseline, where the change
  comparison can never fire. Residual risk, stated plainly: a wrapper-launched
  client completely silent for the whole grace period is shut down, including a
  client that is itself PID 1. Prefer `exec` in
  the launcher — a launcher that replaces itself keeps its pid and this never
  fires — or leave the feature off. POSIX-only; the detached daemon runs its own
  lifespan and is unaffected.

- **`stm_surfacing_stats` opens with a health verdict** (#860, issue #363, part
  of #351).
  The output starts with raw counts and grows past 50 lines once skip reasons,
  outcomes and cache buckets fill in, so the operator's first question — "is
  surfacing healthy?" — was the one thing the tool did not answer. It now
  renders `Verdict (this process, since start): FAULTY — 40 of 45 LTM attempts
  faulted (88.9%); top fault: circuit_open 40` immediately under the header.
  The ratio counts only attempts that reached the LTM: fault skips (circuit /
  LTM) and timeout/error outcomes over those plus surfaced results and
  `no_results_*` completions. Gate-level skips are decided before any LTM work
  and are excluded from both sides, so a thousand `gate_cooldown` skips cannot
  dilute an outage into `HEALTHY`. Bands are `FAULTY` at 75%, `DEGRADED` at
  25%, and `insufficient data` under 10 attempts — an advisory on three samples
  misfires more often than it helps. The thresholds are anchored on a 44-day
  dogfood distribution where every LTM-outage day sat at 75.9-100% and every
  ordinary day at or below 62.8%; they are constants, not config, because the
  bands *are* the meaning of the words. The verdict is additive on top of the
  healthy/fault skip partition from #362, not a replacement for it, and is
  deliberately fault-only: helpfulness is not an input while
  `surfacing_feedback` has no recorded distribution to anchor a target band
  against (#364 stays open). Scope is one process since start, as the label
  says — `mms stats` remains the persisted 7-UTC-day fault view.

  **Behavior change**: `stm_surfacing_stats` output gains a `Verdict` line
  immediately under the header, so tooling that indexes this output by line
  number must adjust. The counters below it are unchanged.

- **`mms selection feedback` labels a recorded tool selection** (#853, part of
  #469). The selection log's `feedback` event has been schema-pinned since #467
  with nothing to produce it, so the learning stage had only the implicit
  "which advertised tool did the model call" signal. This is its first
  emitter: `mms selection feedback --selection-id <id>` labels a named row,
  `--last [--server X] [--tool Y]` resolves the most recent *labellable*
  selection in append order — a row it would refuse by id is skipped, so the
  answer can be older than the newest line — and prints which one it resolved
  to before writing. Both labels are
  three-valued — `--no-user-corrected` records that the selection was *right*,
  which offline evaluation needs as much as the negative case, while omitting
  both forms records nothing for that field, and passing both is a usage error
  rather than last-flag-wins. Resolution happens before the write, so a
  mistyped id exits 1 (`not_found`) instead of appending a label that joins to
  no selection; `--last` additionally prints the resolved selection and asks
  for confirmation, and refuses non-interactively — a pipe, CI, or `--json` —
  without `--yes` (exit 2, `confirmation_required`) rather than prompting where
  nobody can answer or writing unasked. The command reports whether the label
  actually reached disk — the sink swallows write faults so a telemetry problem
  cannot break a proxied call, so a failed or redacted append exits 1
  (`write_failed` / `write_redacted`) instead of claiming success — including
  a short `os.write` that could not be repaired, which writes no record (the
  unparseable fragment it leaves stays put: rolling it back would rewind a file
  the proxy appends to concurrently). A short write missing *only* its trailing
  newline is the exception: the byte is restored, the record is complete and
  readable, and reporting a failure would invite a retry that duplicates the
  label. Refused too is an append whose file was rotated away
  underneath it, which is detected rather than prevented (see below). The label's
  append is durable, unlike the call-path emitters': the descriptor — and the
  directory entry too when the append created the log — is `fsync`-ed before
  success is reported, so an unclean shutdown cannot swallow a judgement the
  operator was told exists. When that flush or the following `close` fails,
  the record's bytes are already complete in the file, so the command reports
  `write_unconfirmed` (exit 1) and says a re-run is safe rather than picking
  one of two verdicts it cannot support. Only rows the command can label
  honestly are labellable: an unsupported `schema_version` (offline replay
  drops those records outright) or a missing `ranker_version` (the label would
  be filed under a cohort the command invented) exits 1 (`unusable_record`) and
  is skipped by `--last`. The `stm_selection_stats` aggregate frames lines the
  same way too, reading raw bytes rather than decoded text, so a record
  truncated mid-character is counted as malformed and skipped instead of
  raising `UnicodeDecodeError` — which is not an `OSError`, and so escaped the
  one guard that observability path had. Both readers
  now load the log through one `TelemetryReader` — segment discovery, line framing, the size cut, decoding,
  schema and event admission, and append-order stamping live there rather than
  being re-derived on each side, after four review rounds in which the two
  parted company over exactly those rules. Resolution therefore counts records
  exactly as the replay loader does — parsed from raw bytes, so a record truncated
  mid-character is skipped rather than repaired into a different string than
  the one replay reads; the same maximum line length; the active file's
  unterminated tail ignored, since that is a record still being written;
  equal duplicates folded — equal as *records*, so `1` and `1.0` are one value
  while `true` and `1` are not; and a `selection_id` whose copies disagree
  refused (`unusable_record`), because replay discards that selection outright
  and marks the run invalid — so the two cannot disagree about which selections
  exist. The target is re-verified by identity, not mere presence, after the
  confirmation: a copy landing in that window exits 1 (`selection_changed`)
  rather than labelling a record the operator never saw. A segment that cannot
  be *read* — not merely opened — refuses (`log_unreadable`) instead of being
  skipped, since skipping the newest one would promote an older row to "most
  recent". An append that finds
  an unterminated last line now writes its own leading newline, so a crash
  mid-record cannot fuse the next record onto the fragment and have it reported
  as written. `--last` refuses without `--yes` when *either* stream is not a
  terminal: with stdout piped the prompt and the resolved selection go into the
  pipe while the command waits on an answer nobody was shown. Resolution
  runs under an advisory rotation lock and the target is re-verified under it
  after confirmation, so a rotation can neither rename segments mid-scan nor
  evict the agreed selection before the write (`log_rotated` / `log_busy`,
  nothing written). The writer takes that lock only when it has already decided
  to rotate and defers instead of waiting, leaving the per-record append path
  lock-free. A labelling session's hold on that lock — a whole
  multi-segment scan, during which it destroys nothing — no longer makes an
  over-threshold writer refuse every append for its duration. Separately, an
  append can no longer be reported as written after rotation destroyed the file
  it was writing to: the appender holds a descriptor, and `max_backups: 0`
  unlinks that inode outright while every other setting evicts it once
  `max_backups + 1` rotations have shifted it past the last backup slot. The
  append now checks that its descriptor's inode still has a name before
  reporting success, exiting 1 with `write_failed` when it does not and
  `write_unconfirmed` when the probe could not run. On the call path that is a
  detector rather than a guarantee — it describes the instant it ran — and it
  turns a silent loss into a counted one for the price of one `fstat` and no
  lock. The labelling command gets a stronger statement instead: its
  append, its status check and its success report now all happen inside the
  rotation guard it already took, giving a linearization point at the moment
  success is emitted — when it prints `ok`, the label is in the log and no
  rotation has intervened since the write. Not a promise about any later
  instant, and scoped to writers that respect the advisory lock.
  `stm_selection_stats`' `rotated_backups` no longer counts either lock file
  (or any non-numeric sibling) as a backup. The label inherits the labelled selection's
  `ranker_version` and `trace_id`, so it lands in that call's cohort rather
  than the emitter's. Nothing on the proxy's call path emits this event and
  nothing is planned to: the client model never sees a `selection_id`, so the
  stream carries operator judgement at operator volume — ADR 0001 states that
  and `tests/test_docs_sync.py` pins it by *reachability*: every scope in
  `src/` that reaches `log_feedback` through any chain of identifier mentions
  is enumerated, so a future request-path emitter fails CI until the ADR is
  rewritten — including one that routes through the labelling command's own
  append helper rather than naming the emitter. A name-and-alias walk, not call
  or data flow: it over-approximates rather than under-approximates, and does
  not see reflection.

- **`mms selection replay` keeps a conflicting `selection_id` out for good**
  (#853). Two copies of one id that disagree removed the selection and marked
  the run invalid, but a *third* copy found an empty slot and reinstated it —
  so a contradictory history could still be counted as one selection, with
  whichever copy happened to arrive last standing for it. The id is now
  poisoned monotonically, and every further copy is counted as a conflict.
  `mms selection feedback` refuses to label the same ids, through the one
  shared duplicate test (`records_conflict`) rather than a second opinion about
  what a duplicate is — which also means numerically equal copies (`1` and
  `1.0`) are one record to both, as they are in JSON.

- **A proxy environment that was ignored entirely no longer reads as an unset
  one** (#853). `collect_proxy_env_overrides` drops a bare
  `MEMTOMEM_STM_PROXY` payload that is not valid JSON, or that decodes to
  something other than an object — the server refuses to start on exactly that
  environment — but the resulting overlay was indistinguishable from "the
  operator set nothing", so `mms selection feedback` could fall back to the
  default log and label a file nobody chose. `EnvOverlayResult` now records
  those variables (`rejected`) and `load_from_file_with_status` reports them as
  `env_error`, whether or not a config file exists, so the command refuses with
  `config_invalid` and names the variable (never its value). A bare `null`
  payload is unchanged: it resolves to the field defaults, which is what an
  empty overlay already expresses.

- **Selection telemetry records the tool-graph's per-candidate facts, not just
  the risk score they produce** (#852, part of #469). Each entry in
  `candidate_features.ranked_candidates` gained a `graph_facts` object
  carrying the external graph's `rank_features` row for that tool —
  resolution (`found` / `ambiguous`), grant (`permitted`), `verdict`,
  DENY `classification` and `deny_path_count`, the `is_drifted` /
  `is_unmapped` / `has_unbacked_edges` facts, the four annotation hints, and
  the `risk_score` itself — or `null` when the graph said nothing about that
  tool. Previously only a positive `risk_score` survived, folded into one
  scalar penalty, so a clean candidate and an unresolved one were both simply
  absent; the learning stage needs those apart. Graph-authored text stays out
  of the log by construction: `tool_key` and the DENY evidence `deny_paths`
  are dropped at the parser (the paths survive as a count), and an unfamiliar
  `verdict` / `classification` value records as `other` rather than the
  upstream string. **Behavior change**: with `toolgraph` enabled, the
  best-effort `rank_features` startup query now also runs when
  `risk_penalty_scale` is `0` and `selection_telemetry.enabled` is set — that
  one response carries both products, and gating the facts on the penalty
  knob would lose them for anyone who turned penalties off. With both off it
  is still skipped. The #494 consult cache stores the facts beside the
  score map, so the first start after upgrading re-runs one full consult
  (rows written by earlier versions carry no facts, and the sparse score map
  they do carry cannot have the dropped rows recovered from it).
  In portable-bundle mode only `risk_score` is populated: a compiled bundle
  carries the decision, not the row behind it, and — like the live consult —
  it now records a penalty only once scaling leaves one, so
  `risk_penalty_count` cannot report demotions under `risk_penalty_scale: 0`.
  A reported score that is not a finite number is recorded as `null` rather
  than travelling into the log and the cache as a token strict JSON readers
  reject; a repeated candidate ref (an upstream contract violation) keeps its
  last *positive* penalty, as before, while its facts describe the last row. `stm_proxy_health` gained a
  `N with recorded graph facts` count on the active line, since with penalties
  scaled to `0` the existing penalty count cannot distinguish an enrichment
  that ran and found everything clean from one that never ran.

- **`mms doctor` gained an `env overrides` check, and a failing bare
  `STMConfig()` now says so instead of degrading in silence** (#850). Several
  construction sites read only the `surfacing` or `hook` subtree, but a
  validation failure anywhere in `proxy` fails the whole construction — so a
  broken `MEMTOMEM_STM_*` variable turned surfacing off, or stopped the
  daemon, with nothing printed. Five sites now emit one WARNING naming the
  implicated variables, names only and never values: three in `mms hook`,
  `mms daemon`'s config load, and `daemon.server.run()`. Two CLI boundaries —
  `mms hook install` and the registration command — render the failure as a
  clean error instead of a traceback, so `mms register --json` still emits its
  result document. The new doctor check reports `bare STMConfig() constructs —
  hook/daemon env path healthy`, or warns that `bare STMConfig() fails — hook
  surfacing/compression degrade to pass-through (logged per call) and the
  daemon cannot start`, reading the ambient environment rather than the
  `--config` file because that is the view the hook and daemon get. Variable
  names are appended when the failure is a validation error the hint can
  attribute; a malformed JSON payload raises a settings error it cannot, and
  that row carries the message alone. **Behavior change**: new WARNING lines
  on the affected paths, a `ClickException` where those two commands
  previously raised a traceback, and one more doctor row; the check can only
  WARN, so no exit code changes. This does not make the readers tolerant of an
  unrelated `proxy` failure — issue #847 tracks that half and stays open. A
  detached daemon whose config fails to build still has no file log
  destination, since `data_dir` is unknowable from that config; the doctor
  check is the coverage for it.

### Changed

- **Behavior change**: **retries after an ambiguous tool-call failure now
  require affirmative idempotence evidence** (#958). Previously only a per-attempt
  timeout was replay-gated; a connection reset or EOF was retried for every
  tool. Once `session.call_tool` has been entered, any failure — reset, EOF,
  timeout, retryable MCP error — may have committed the upstream side effect,
  so STM replays a call only when the tool carries `readOnlyHint: true`
  (without a contradicting `destructiveHint: true`) or an explicit per-tool /
  per-server `cache: true` override. Two defaults flipped with it:
  `cache.tool_annotation_policy: ignore` and unknown servers are now treated as
  replay-*unsafe* rather than replay-safe. **Operators running
  `tool_annotation_policy: ignore` therefore lose retries entirely with no
  config change on their side** — `max_retries` and `reconnect_delay_seconds`
  become inert for those tools. Opt individual tools back in with
  `cache: true` where replay is known to be safe. A replay-unsafe failure still
  reconnects for the next call; it just does not re-invoke the tool.

- **Documented how an advertised tool description is assembled** (#923, issue
  #896). No STM-native surface renders the assembled description —
  `stm_proxy_stats` and `stm_proxy_health` report counts, and the `mms` commands
  report configuration and health but never the description text. Listing tools
  from the client shows the exact result; understanding how it was built was
  left to the docs, and on this subject they were wrong. The proxy-config
  reference
  stated flatly that "per-server and per-tool values override global proxy
  settings". `max_description_chars` composes as `min(server, global)` instead,
  so raising only the global value does nothing whenever a per-server value is
  the stricter one — and nothing reports that. (`strip_schema_descriptions`
  composes too, as `server or global`; both are now named.) The same paragraph
  described `description_override` as replacing the advertised description, when
  the override supplies the *source text* and is truncated and suffixed like any
  upstream text. Across all of `docs/`, the `[proxied] ` prefix every proxied
  tool carries was named in exactly one table cell — the environment-variable
  row #921 had just rewritten — and explained nowhere.
  `docs/compression.md` documented the
  selective and progressive convention suffixes while omitting the `hybrid` +
  `tail_mode: "toc"` one entirely.

  A new **Advertised tool descriptions** section in the proxy-config reference
  now owns this explanation — the three parts that compose the string, the exact
  cap and its `32` floor, the `min` composition, the suffix-wins-then-dropped
  rule, what an empty source text produces (a shape #922 proposes improving),
  and the fact that the cap is applied at registration rather than on hot
  reload. The compression guide and the configuration hot-reload table keep only
  what a reader needs where they stand and link to that section for the rest;
  the table also stops promising that every `tool_overrides` field reaches a
  client on the next call, which holds for how a response is compressed but not
  for the fields that shape the advertisement. Review of this
  documentation turned up a real mismatch, filed as #924 and documented rather
  than papered over: a global-only `default_compression` drove calls but not the
  advertisement, so such an upstream advertised no convention suffix. That is
  fixed below in the same release, and the section describes the fixed behavior.
  Also corrects `tool_relevance`'s claim that the
  ranked document is "what the client actually saw": it omits the prefix and
  caps serialized schemas at 2000 characters, and since BM25 normalizes by
  document length, neither divergence can be waved off as a constant.

- **One config snapshot per proxied request** (#889, closes #871).
  `ProxyManager._config` is a property over the hot-reload loader, so each
  textual read cost a `stat()` and two reads within one call could land on
  either side of a reload. The existing per-request `cfg_snap` pin moved up
  into `call_tool`, and now reaches the relevance ranker, the cache key, and
  every pipeline stage. Measured over a SELECTIVE-plus-cache configuration, a
  steady-state request with Toolgraph off went from 6 loader reads to 2 — the
  request snapshot plus one live read in the Toolgraph enforcement gate. Bundle
  enforcement costs the same 2, adoption included: the gate takes ONE live read
  and threads it through the refresh, the rejection and the verdict, so that
  whole decision is one generation rather than five reads that could disagree.
  The advertisement build runs on one generation for the same reason, and so
  does startup: `start()` read `toolgraph.enabled` and `toolgraph.source`
  separately with the refresh taking a third read of its own, so a reload
  landing between them could enable a strict profile and then adopt nothing at
  all — enforcement on, no verdict, silently.

  The split is by lifetime: values scoped to one call ride the snapshot, while
  persistent state whose contributing config is NOT fully represented in its
  rebuild key keeps reading live — the selective compressor's scorer (which
  rebuild-keys only on the selective block), the never-rebuilt fact extractor,
  and the Toolgraph bind maps. A snapshot pinned before the upstream call would
  freeze the pre-edit generation there for every later call. Caches keyed on
  exactly the config that built them, like the LLM compressor, are safe either
  way. Toolgraph enforcement is excluded for a related reason: its verdict must
  agree with the withhold state the reject path derives from live config, and
  evaluating it against a pinned profile lets a request walk past a withhold
  that state had just recorded.

  Shared components that OUTLIVE the request need their own rule. The relevance
  scorer is written only by the caller holding the newest generation: a request
  whose pin has been superseded still gets a scorer built from its own config
  but does not publish it, so interleaved requests cannot rebuild that
  singleton backward.

  The selective compressor and the progressive store need a stronger one,
  because they hold the chunks behind every outstanding `stm_proxy_read_more`
  and `stm_proxy_select_chunks` key: every request now works on the store of
  the NEWEST generation, so a rebuild is always forward. Both directions were
  wrong on their own. Letting a superseded pin publish its own config replaced
  a live store and stranded keys the client already held. Merely reusing
  whatever was cached was no better: when that is an older generation's store,
  the request mints its key there and the next live request closes it, so the
  key is returned and then reports "not found or expired". Store-wide eviction
  is still refused to a superseded pin, which carries a policy that could
  delete the current generation's live keys.

  This covers the request that DECIDES which store to use. It did not close a
  narrower pre-existing race — a worker that had already decided and was still
  running — which is tracked as #898 and fixed by the entry below.

  A request stays on the 2-read baseline even when it constructs the selective
  compressor: the build publishes under one resolved generation and takes its
  scorer from that same object, so the extra read is paid only in the stale
  window. Only the fact extractor still costs one of its own, since it is built
  from live config by design and rides no publication generation (3 cold, 2
  once warm). **Behavior change**:
  for per-request decisions — including `mms surfacing <server> off` — a config
  edit landing while a request is in flight now applies from the next request
  instead of taking effect partway through the pipeline. Long-lived
  construction and Toolgraph bundle enforcement are the stated exceptions and
  still consume live config during that same request. Hot reload stays
  restart-free for those per-request decisions; the pre-existing exception is
  the fact extractor, which is built once and never rebuilt, so a later
  `extraction` edit needs a restart (#890, unchanged here).

  One loader change rides along because the generation guards need it:
  `ProxyConfigLoader` gained a `current` accessor that answers "is this pin
  still the newest generation" without a `stat()`. It reports the last config
  the loader SEEDED or successfully LOADED — deliberately not "the last object
  `get()` returned", since the unseeded fallbacks build one per call without
  recording it, and `None` then reads as "no generation to compare against",
  the safe answer for an identity check.

- **Environment-override warnings now name the variables by measurement
  instead of inference** (#844, closes #843). Provenance was reconstructed
  after the overlay resolved, which could not be checked against anything; a
  variable is now credited by removing it, re-resolving the rest of the
  environment, and seeing whether the error survives. Across twelve probe
  environments six hints are byte-identical and six change, each a fix: an
  innocent `…CACHE__ENABLED` is no longer named, a variable set in lowercase
  renders the operator's own spelling rather than an uppercased name that does
  not exist, a payload and a deeper variable supplying the same bad value now
  name both, and a case that produced no hint at all now produces one.
  **Behavior change**: warning text only — which configs load, and what they
  resolve to, is unchanged.

- **The environment overlay resolves through pydantic-settings itself**
  (#842, closes #837). `collect_proxy_env_overrides` hand-reproduced the
  server's resolution — prefix matching, case folding, `__` explosion,
  complex-field detection, JSON decoding, field-key canonicalization — and is
  now an `EnvSettingsSource` call. Fifteen of sixteen probe environments
  resolve byte-identically; the sixteenth is a difference kept on purpose,
  since a malformed complex value has to stay a raw string so validation names
  the field the warning is built on. Reviewing the replacement also settled a
  disagreement the hand-written version carried: a block payload spelling a
  model field in another case does not merge with a deeper variable addressing
  that same field, so the overlay no longer reports a config the server does
  not run (`EXTRACTION='{"LLM": {"provider": "ollama"}}'` alongside
  `EXTRACTION__LLM__LLM_TIMEOUT_SECONDS` claimed `ollama` was configured while
  `STMConfig()` rejects the config for the default provider).
  **Behavior change**: none external — that disagreement was introduced by
  #836 earlier in this same unreleased cycle and never shipped, so against
  0.2.0 both spellings resolve to the same fragment as before.

- docs: the reviewed-resume guide is rebuilt on the `mcp` 2.x stack (#827).
  [0.1.45] recorded that the guide repeated its `mcp<2` constraint on the
  `uvx` command STM uses to launch the LTM server (#800); with core 0.4.0 and
  memtomem-stm 0.2.0 both declaring `mcp[cli]>=2,<3`, repeating that
  constraint now makes the environment unresolvable rather than merely
  under-pinned. Both `uv tool install` lines and the `LTM_MCP_ARGS` export
  drop it, and the stated floors move with them. **Behavior change**: none
  external.

### Fixed

- **A signal, a wedged teardown, or a leaked child can no longer leave the
  server or its upstreams running** (#910, #911 and #913, issue #906). Three of
  that issue's four directions, in the order they run. `SIGTERM`/`SIGINT` now
  run the full teardown and exit `0` instead of killing the process with its
  stdio children orphaned, or hanging. The handlers stay installed across
  teardown — handing the signals back would put SIGTERM's default disposition
  in charge of the very window this shutdown exists to survive — and a second
  signal instead takes the immediate-exit path and exits `128 + signum`, while
  the signal that started the teardown does not re-enter it. Some of the
  cancellable waits inside the teardown carry ceilings and some steps carry
  none; read `server.py`'s lifespan for which is which, since that division
  moves with the code. What matters for a reader is that no ceiling is the
  exit guarantee: cancelling a wait does not stop work that swallows
  `CancelledError`, and it cannot touch a synchronous call at all. The
  guarantee is a watchdog, armed only between teardown starting and finishing,
  which exits the process 1 after a CRITICAL line when the teardown overruns
  `MEMTOMEM_STM_TEARDOWN_WATCHDOG_SECONDS` (default 60). It is a backstop and
  says so: `0` disables it, and a thread it cannot start leaves the shutdown
  running without it rather than failing the shutdown. What survives teardown
  is then swept: direct children still alive are SIGTERM'd, then SIGKILL'd, and
  their pids logged at WARNING under `memtomem_stm.utils.child_reaper`.

  **Behavior change**: where the handlers install — POSIX, on a main-thread
  event loop — a signalled shutdown exits `0` after a real teardown rather than
  dying or hanging, and a ceilinged step that overruns while still taking
  cancellation is abandoned with a WARNING naming it. An overrunning teardown
  exits 1 rather than living on, while the watchdog is enabled and armed. A
  leaked child is killed rather than orphaned, and a clean shutdown that could
  take a startup baseline and finds nothing logs nothing; without a baseline
  the sweep is skipped with a WARNING saying so. The sweep is a no-op on
  Windows and wherever `pgrep` is unavailable, so it can never itself be why
  the process fails to exit. Signal installation never fails startup — a
  non-main thread cannot install one, and Windows has no
  `add_signal_handler`, so on those the old behavior stands. The fourth
  direction, a client that leaves without closing stdin, is the opt-in backstop
  under Added (#915).

- **A retire task cancelled before its first step no longer strands the
  connection it was closing** (#961, issue #952). `_release_connection_session`
  adds the generation to `conn.retiring_generations` before creating the close
  task, and `_close_retired_generation` discards that marker only from inside
  its own body. A task `stop()` cancels before it ever runs therefore leaves the
  marker permanently, and `stop()`'s drain loop skips any generation still
  marked — so neither path closed the retired owner. The generation set is
  replaced by a `retiring_tasks` map from generation to the task closing it, so
  the entry is owned by the code that created it and a task that never starts
  leaves nothing behind for the drain to skip.

  **Behavior change**: an orphaned stdio child process, or an open HTTP
  transport, no longer survives shutdown through this window — the same leak
  class the parent-liveness backstop exists to prevent. Nothing changes when the
  retire task runs normally.

- **A hot config edit is no longer dropped by a reconnect that was already in
  flight** (#962, issue #959). `_reconnect_server` coalesced concurrent
  reconnects by comparing `conn.reconnect_generation` alone, which answers
  "another reconnect finished" and not "the connection now matches the config I
  was asked to install". A background recovery reconnect running on the old
  settings could finish first, advance the generation, and make a
  config-change reconnect conclude its work was already done. Coalescing now
  compares the connection identity — the requested transport fingerprint against
  the installed one — so a reconnect returns early only when the settings it
  carries are the settings in place. The fingerprint is the frozen view of the
  fields the active transport consumes: `transport` always, then `command`,
  `args` and `env` for stdio, or `url`, `headers` and
  `connect_timeout_seconds` for a network transport.

  **Behavior change**: an edit to any field of that fingerprint that raced a
  recovery reconnect now takes effect instead of being silently dropped until
  the next restart. Two concurrent detections of the same edit still collapse
  into one reconnect, a prefix-only edit still skips, adding or removing a
  server stays restart-only, and the generation is still bumped only on success.

- **The per-key stampede guards no longer let a late arrival run alongside a
  queued waiter** (#946, issue #878). Both guards — in `ProxyManager` and in
  `SurfacingEngine` — popped the per-key lock entry in `finally` while still
  holding it. A caller queued on that lock is then orphaned onto an entry no
  longer in the registry, so the next arrival installs a fresh lock under the
  same key and runs concurrently with it. The window is harmless whenever the
  first caller's result populated the cache and that row is still readable; it
  bites when it stored nothing — a swallowed `cache.set` failure, or an empty
  LTM result that is deliberately not cached. The locks are now refcounted and
  removed only when the last holder leaves.

  **Behavior change**: no MCP or response-shape change. Cache-eligible
  same-key misses that previously could overlap are now serialized, so the
  observable difference under the triggering pattern is fewer concurrent
  upstream calls and LTM searches, and no empty-list overwrite of a populated
  surfacing cache entry. A disabled cache, a non-positive TTL, and anything else
  that never reaches the guard are unaffected. The Python surface grows one
  internal module, `memtomem_stm.utils.keyed_locks`.

- **Surfacing fault episodes close when surfacing recovers** (#885, issue #869).
  `last_recovered_at` had exactly one writer, hard-guarded to the diagnostic
  kinds. Every real fault kind — `circuit_open`, `error_timeout`, the `ltm_*`
  family — had no recovery writer and no call site at all: the engine's success
  path only reset the in-memory breaker, so a fault row stayed open for its
  whole retention window. In the dogfood database both fault streams had been
  quiet for days while `mms stats` still warned about ongoing degraded LTM. A
  successful surfacing round trip now closes the open episodes for that key in
  one update, and `record_fault` clears the recovery stamp so a re-break reopens
  the episode.

  **Behavior change**: `mms stats` warns about degraded-LTM faults only while an
  episode is open. The fault counts and the `last fault:` line still render,
  followed by a line saying surfacing has since completed a successful LTM round
  trip. A database written before the recovery column existed cannot tell the
  two apart and keeps the unconditional warning. `read_surfacing_summary` gains
  `active_faults` and `faults_recovery_supported`; the raw `faults` dict is
  unchanged.

- **An unexpected error from a policy bundle reload no longer takes down the
  server or the request** (#882, issue #866). The startup bundle refresh caught
  `OSError` and `PolicyBundleError` only, so any other exception escaping the
  reload — a malformed bundle, or an internal loader, `stat()` or config error
  — aborted the whole MCP server instead of degrading the toolgraph feature.
  The same reload runs on every proxied `tools/call` and on each advertisement
  build, so the crash reached live requests too. Unexpected classes are now
  mapped onto the same rejection semantics the documented failures use.

  **Behavior change**: at startup the server starts with toolgraph degraded
  under the review profile, or fails with the policy-shaped
  `ToolgraphStartupError` under strict, instead of propagating the raw
  exception; at runtime the proxied-call gate fails closed with the policy
  `ToolError` under strict, or keeps serving under review. `OSError` and
  `PolicyBundleError` keep their rejection mapping and warning format, and now
  also clear the stamp, so a transient failure on those classes recovers where
  it could previously stick. `CancelledError`, `KeyboardInterrupt` and
  `SystemExit` still propagate. No change for a healthy reload.

- **Background index and extract stages are capped, and `stop()` cancels what
  outlives its drain** (#884, issue #868). Fire-and-forget stages accumulated
  with no cap — the task count was bounded only by the request rate — and
  `stop()`'s drain gave up after eight passes, logged "leaking them" and cleared
  the set, leaving those tasks running against resources being torn down. One
  choke point, `_spawn_background()`, now owns the cap, the tracking set and the
  done-callback together.

  **Behavior change**: a background stage is shed while 64 tasks are already in
  flight, where previously every one was spawned. A shed auto-index no longer
  returns the `[Indexing…] · scheduled` footer and records `index_ok=False` and
  `shed` instead of a pending-looking `None`. `stop()` returns within its drain
  budget even when a task delays or suppresses cancellation, cancels the
  survivors instead of abandoning them, and keeps any straggler tracked. While
  that drain runs, new background work is refused and a `tools/list_changed`
  notification is refused rather than scheduled.

- **`close()` on the LLM helpers is bounded, and the fact extractor drains at
  all** (#883, issue #867). `LLMCompressor.close()` awaited its idle gate with
  no ceiling, and `ProxyManager.stop()` awaited that unguarded — in practice
  the in-flight compress is bounded by its own timeout, but nothing in `close()`
  enforced it. `FactExtractor.close()` had no drain whatsoever, so `aclose()`
  could land under a live request and tear the httpx transport down mid-call.
  Both now share the bounded `InFlightGate` and `drain_or_warn()` helpers.

  **Behavior change**: the drain in `close()` is bounded at the captured
  deadline plus two seconds, logging a warning and closing the client anyway at
  the ceiling; the subsequent `aclose()` is unbounded as before, so total
  `close()` duration is not capped. `FactExtractor.extract()` gains one new
  degrade-to-heuristic path, for a close in progress or a closed extractor whose
  client reference was resurrected. No change on any path where the drain
  completes normally.

- **A hung LLM extraction is bounded by `llm_timeout_seconds`** (#863).
  `FactExtractor._extract_llm` awaited the provider call with no `wait_for`,
  unlike its explicitly mirrored sibling `LLMCompressor.compress`. The httpx
  client timeout covers socket phases only, so a provider that accepts the
  connection and then stalls mid-body could hold the caller for up to a minute
  — and with `extraction.background: false` that await sits inline on the
  tool-response path.

  **Behavior change**: a hung extraction fails over to heuristic extraction
  after `llm_timeout_seconds` instead of holding the pipeline for as long as the
  transport allows. Repeated expirations now count toward the existing
  extraction circuit breaker; previously a hung call never returned, so it could
  not be booked as a failure at all.

- **A retirement claim is marked rather than removed while the close runs**
  (#905, issue #904). `ProxyManager._close_retiring_extractors` claimed an entry
  by removing it from the registry before awaiting its `close()`, handing it
  back only if that close failed or was cancelled. For the length of a close the
  instance was in no set at all, invisible to every other pass including
  `stop()`'s — so a `stop()` that ran during one saw nothing to drain and
  finished, leaving no retry point.

  **Behavior change**: none on the ordinary paths. `stop()` still does not wait
  for another task's close; it just no longer walks past the instance and loses
  it.

- **`mms hook` no longer exits non-zero when an unguarded step fails** (#881,
  issue #865). The hook contract is "always exit 0, degrade to passthrough", but
  several per-invocation steps ran outside any barrier — the runtime env
  overrides, the payload read, host resolution, adapter lookup, serialization,
  and the final stdout write, which caught `UnicodeEncodeError` only. The inner
  guard also caught `Exception` alone, so a `SystemExit` escaping the
  orchestrator became the process exit code. One top-level `BaseException`
  barrier now wraps the whole body.

  **Behavior change**: a previously escaping exception exits 0 with the
  pass-through fallback instead of a non-zero exit the host reads as a hook
  failure on every built-in tool call. No change on any success or
  already-guarded path — the serialized output is byte-identical.

- **`metrics.max_history` is enforced per source, so hook churn cannot evict
  proxied-call rows** (#864). The
  retention cap was table-wide FIFO, and its two writers have wildly different
  rates: the `mms hook` path writes one row per built-in host tool call and
  outpaces proxied MCP traffic by orders of magnitude. In live data on one
  machine, hook rows held 9,969 of the 10,000-row cap, leaving 31 surviving
  `mcp` rows — and the tuner and error aggregations in this store are
  `mcp`-scoped, so their sample had been starved to uselessness. `_trim` now
  enforces the cap within the source of the row just written, backed by a
  `(source, created_at)` index.

  **Behavior change**: `metrics.max_history` becomes a per-source cap instead of
  a table-wide one, so the table's worst case grows to the cap times the number
  of distinct sources — about 20k rows instead of 10k at the defaults, with two
  sources today. No config shape changes and existing databases migrate
  transparently.

- **The `mms hook` metrics write no longer pays a schema cycle and a full
  partition scan per invocation** (#886 and #888, issue #870). The hook opens a
  short-lived metrics store on every built-in host tool call. `initialize()`
  re-ran work that is invariant after the first run — the base DDL, a
  `PRAGMA table_info` probe with sixteen conditional migration checks, and three
  commits — and `_trim` then ran a `COUNT(*)` covering-index scan over the
  writer's partition, which in steady state sits at the cap. Measured on a
  checkpointed database at the default cap, that scan was 0.387 ms of a 0.43 ms
  `record()`, and it grew linearly with `max_history`. The DDL and migration are
  now gated on a schema stamp, and the trim runs on an interval boundary rather
  than on every write.

  **Behavior change**: `max_history` becomes an approximate cap on the write
  path. While a source is being written its partition stays within the cap plus
  the interval — at most 64 rows, about 0.6% at the default — and returns to the
  cap at the next crossing. Caps of 199 or less are unaffected and stay exactly
  enforced, and the reconcile pass in `initialize` is still exact. A source that
  stops being written keeps whatever excess it had until it is written again.

- **Importing the CLI group no longer pulls in the MCP SDK** (#862). `mms hook`
  runs on every built-in Read, Grep, Glob and Bash call in a host that wires it,
  and each invocation imported `cli/proxy.py` — where seven eagerly registered
  command families dominated the cost. Importing the group took about 341 ms, of
  which roughly 230 ms was the selection family reaching `proxy.manager` and
  through it the whole MCP SDK. The families now resolve from a name-to-module
  registry on first access, removing about 271 ms of that import; a hook
  invocation additionally imports only the hook command itself.

  **Behavior change**: none external. `--help` and shell completion still list
  and resolve every command, through `list_commands` and `get_command`.

- docs: the auto-tuner's no-op region is described as the two independent gates
  it has been since #353 part 2, not as a single `[0.2, 0.6]` band on one axis
  (#861). The old phrasing also implied that a low negative ratio lowers the
  threshold, which is the pre-#353 branch that `partially_helpful` ratings made
  misfire.

- docs: the reviewed-resume guide's install pins widen to admit the releases a
  reader would actually install — `memtomem[all]>=0.4,<0.6` and
  `memtomem-stm>=0.2,<0.4` — keeping the schema-4 floor the guide states, and
  README and `docs/surfacing.md` name every core the released-core smoke covers
  instead of stopping at 0.3.13 (#972). The weekly compatibility advisory gains
  a core 0.5.0 row, verified before it was added: the smoke passes against a
  0.5.0-only environment, so that release still advertises `context_compose`
  schema 4, and it declares `mcp[cli]>=2,<3` itself, so the row needs no pin.

- ci: the CLA workflow no longer locks a pull request that was closed without
  being merged (#969). `contributor-assistant/github-action` defaults
  `lock-pullrequest-aftermerge` to `true` and acts on the `closed` event without
  asking whether the pull request was actually merged, so closing and reopening
  one to retrigger CI locked its conversation — after which every later comment
  job on it failed with `HTTP 403`.

- **`mms daemon stop` no longer reports failure on a daemon that stopped
  correctly** (#964, issues #954 and #966). The wait for teardown also probed the
  host/port read from the handshake *before* shutdown, and that probe carries
  no identity — when the OS handed the daemon's ephemeral port to an unrelated
  listener inside the 5s window, a clean stop timed out and exited 1. The
  handshake alone now ends the wait, which is also the stricter signal: the
  daemon closes its listener first and removes the handshake last. Only an
  entry that is really gone counts — one that is unreadable, unreachable, or
  behind a broken directory link keeps the wait open rather than announcing a
  stop that may not have happened. **Behavior change**: an unreadable
  handshake is no longer reported as no daemon for the *current* config —
  the foreign-fingerprint listing behind `--all` still skips records it
  cannot parse, having no pid or endpoint to act on. `mms daemon status`
  reports one as `stale` with `handshake_unreadable: true` (plain output:
  "handshake present but unreadable — daemon state unknown") instead of
  `stopped`, and `mms daemon stop` exits 1 pointing at `status` instead of
  printing "no running daemon" when a graceful shutdown is declined and the
  record cannot be parsed. A record that cannot be read is not proof the
  daemon is gone; treating it as proof is what starts a replacement beside a
  live one.

- **A connection close cancelled mid-unwind is now finished instead of lost**
  (#967, issue #963). `AsyncExitStack.aclose()` pops each callback off the stack
  before awaiting it, so cancelling a retire task while a callback was in
  flight left that callback gone from the stack and unfinished; the retry in
  `ProxyManager.stop()` then unwound an empty stack, returned cleanly, and
  dropped the resources as closed while `_connections.clear()` took the last
  reference to the transport. The legacy/injected stack path now tracks its
  unwind through a single shielded task, the way owner-managed connections
  already did: a cancelled caller no longer interrupts the close, and every
  retry joins that one unwind rather than re-entering it. Owner-managed
  connections — every connection the proxy establishes itself — were never
  affected.

- **An oversized server-to-client request is now answered instead of dropped**
  (#968, issue #960). `max_upstream_bytes` rejects each inbound MCP message, and an
  over-budget reverse RPC — sampling, roots, or elicitation — used to be
  dropped with a warning. Its id identifies a request whose upstream sender is
  blocked on a reply, so the upstream handler stayed blocked until its own
  timeout, or until the proxy's call timeout and reconnect tore the session
  down. The bounded stream now holds the paired write side and answers such a
  request with an `Invalid Request` error carrying the same id. The reply is
  sent from its own task, never from the read loop: client transports create
  both directions with a buffer size of 0, so awaiting the send there would
  park the dispatcher's only reader — and for stdio that deadlocks, since an
  upstream blocked writing to a pipe nobody drains never reads its own stdin.
  Rejections still waiting on a stalled writer are capped. Oversized
  notifications are still dropped, since nothing waits on them, and an
  oversized result still fails only the single call it belongs to.

- **Response-cache warm starts no longer rescan every cached body for privacy**
  (#950, issue #872). `ProxyCache` now stamps the fingerprint of its storage privacy
  patterns in a component-owned SQLite metadata table. A missing or changed
  fingerprint still performs the full `result` + envelope sweep and removes
  matches before publishing the new stamp. An unchanged fingerprint checks
  only keys queued by SQLite triggers when a legacy or out-of-band writer
  inserts or changes a body; current checked writes dequeue their own key only
  while the published stamp matches their local policy, so an older process
  cannot certify writes during a rolling policy upgrade. The full sweep runs
  without holding the write reservation — holding it across work proportional
  to cache volume would lock a second process out of its own cache for that
  process's whole lifetime — and a repair token published for the duration
  matches no build's fingerprint, so every write racing the sweep stays queued
  to be re-decided under the reservation that publishes the stamp. That same
  reservation is where the queue triggers are compared against the text this
  build ships and replaced when they differ, so a stamp is never published
  over a queue maintained by another build's rules. Write-time rejection and
  read-time scan-and-evict remain in place as immediate guards. **Behavior change**: none
  external; the first open after this upgrade or a later policy change still
  performs the same repair, while subsequent starts avoid cache-size-dependent
  regex work.

- **The proxy boundary now fails closed across trust, retries, response size,
  and surfacing state** (#958). Project-local `.mcp.json` entries selected by
  `mms add --from-clients` require `--allow-project-configs` before any probe,
  write, or prune. Upstream URL/header/env credentials are redacted from
  client errors, logs, and metrics. Once a tool RPC may have reached an
  upstream, STM replays it only with affirmative idempotence evidence;
  additive access increments are never replayed after an ambiguous transport
  failure. Overall call deadlines now include reconnect and backoff, while
  generation leases keep in-flight sessions alive across hot reconnects.
  Complete MCP result envelopes are capped at 40 MiB by
  `max_upstream_bytes` before caching/compression/indexing/surfacing, including
  images, structured content, metadata, and error payloads.

- **Surfacing cache hits no longer manufacture dependency health or consume
  LTM rate slots** (#958). Circuit-breaker recovery is recorded only after a healthy
  live LTM round trip, cached calls refund their eager rate claim, cache keys
  use injective component framing, and configured per-minute limits above 200
  are enforced instead of silently evicting live claims.

- **Operational CLI success now means the requested state was reached** (#958).
  A bulk `mms add --from-clients --validate` is all-or-nothing unless
  `--save-unverified` explicitly acknowledges saving the complete failed
  batch. `mms daemon start` exits non-zero when readiness never arrives, and
  `mms daemon stop` waits for the daemon's handshake to be removed after the
  shutdown acknowledgement before reporting success.

- **The cleaner keeps its markers out of the text entirely** (#949, issue
  #948).
  `_strip_html_jsx` used to swap each code fence and generic type for a
  NUL-delimited marker (`\x00FENCE0\x00`) while HTML was stripped, then put
  them back. That spelling was never reserved — a response carries NUL bytes
  through legal JSON `\u0000` escapes — and the substitution wrote the very
  sequences it later searched for. It cost two ways:

  - **Content was lost on ordinary input.** Two inline-code spans separated by
    the literal text `GEN0` made the boundary between their own markers spell
    a *generic* marker, which restoration then consumed. `` `keep-me`GEN0`and-me`
    List<A> `` cleaned to `\x00FENCE0List<A>FENCE1\x00 List<A>` — both fences
    gone and raw control characters delivered to the client. No hostile
    upstream and no NUL in the response were required; the NULs were the
    cleaner's own markers standing next to each other.
  - **A response could expand quadratically.** A marker the upstream sent
    itself was restored at every occurrence, so one saved item was emitted
    once per copy: 56,006 characters in became 64,056,006 out. This ran
    *after* the `max_upstream_chars` guard, which is applied before cleaning
    and so bounds only the input.

  The fences and generic types are now located as spans and blanked out on a
  separate copy of the text of equal length. The removal patterns — the
  `<script>`/`<style>` rule and the two tag rules — scan that copy, so a
  protected region is one opaque run to them, which is all the markers were
  ever for, and what they match is removed from the result. Every character
  that survives is sliced from the original text by offset, so nothing an
  upstream sends is ever read back as a marker and neither defect is
  expressible rather than merely unlikely. The same input now returns 56,006
  characters and the data-loss input is returned unchanged.

  **Behavior change**: on those two classes of input, and only those. Every
  other response cleans byte-identically, including the corners where the old
  and new mechanisms could plausibly have parted — a tag whose attribute holds
  a fence, a `<script>` that crosses into one, unclosed fences and tags, and a
  close tag formed only by an earlier removal joining the text. Checked
  against the previous implementation on 2,000 generated markdown/HTML/code
  documents and 800 adversarial character-fuzz documents: no divergence.

  The placeholder machinery #877 made linear is removed rather than optimized
  again, and cleaning costs about what it did. A 150 KB tag-heavy body runs at
  4.34-4.42 ms against 4.39-4.50 ms before; a 110 KB fence-heavy body at
  6.46-6.69 ms against 6.02-6.10 ms; a 10 MB body of alternating script blocks
  and tags — the shape that sits at the `max_upstream_chars` ceiling — at
  0.129-0.131 s against 0.128-0.133 s, peaking at 37.5 MiB against 36.8 MiB.
  Peak memory is the one place it is measurably higher: holding the protected
  regions as offsets costs where the old code held them as saved strings, so a
  2 MB fence-dense body peaks at 77.6 MiB against 65.2 MiB, with its time
  unchanged (0.295-0.297 s against 0.305-0.314 s).

- **Code-fence restoration in the cleaner is linear in response size** (#947,
  issue #877).
  `_strip_html_jsx` shields code fences and generic types (`List<T>`) behind
  placeholders while HTML tags are stripped, then put each one back with a
  full-text `str.replace` — one scan of the whole response *per placeholder*.
  Restoration is now a single regex pass per placeholder kind, so the cost no
  longer grows with the product of the two. A 312 KB fence-heavy response with
  5,000 fences and 5,000 generics went from 1076-1102 ms to 6.5-7.2 ms in
  `_strip_html_jsx` (5 runs each, measured against the released code); a 30 KB
  one from 11.1-11.9 ms to 0.61-0.72 ms.

  **Behavior change**: for one class of upstream input the cleaned text
  differs. The placeholders are NUL-delimited (`\x00GEN0\x00`), and an
  upstream response is free to contain that spelling itself. If such a token
  was captured *inside* a saved fence or generic, the old loop put the
  enclosing text back and then a later iteration expanded the token that had
  come out with it — so a response containing `Map<\x00GEN1\x00> List<A>`
  was cleaned to `Map<List<A>> List<A>`, relocating a copy of one region into
  a spot it never occupied. A single pass does not re-scan what it inserts:
  restored content is upstream text and is now left alone. Every other input
  cleans byte-identically, tokens that merely look like placeholders (out of
  range, leading zero) included — those were already passed through.

- **Score-scale diagnostics persist per observation and recover unlatched**
  (#945, issue #944). The `score_scale_mismatch` / `score_ceiling_below_min` path gated its
  durable writes on four per-process in-memory latches, but the
  `surfacing_faults` row is shared by every STM process on the machine —
  `feedback_db_path` defaults to the user-wide `~/.memtomem/stm_feedback.db`
  and every MCP client runs its own proxy. So one process closing an episode
  (the scale gate does this blind on its first suspended batch) silenced
  another that was still observing the mismatch: latched, it never wrote
  again, and `mms doctor` reported all-clear for the rest of the 7-day window
  while the fault continued. A single process cannot produce that, because
  there the WARNING latch is the same state that holds the row open.

  Diagnostics now follow the rule the fault path settled in #869: every
  mismatched observation increments the row — which is also what reopens an
  episode a peer closed — and every healthy or scale-suspended batch issues
  one WHERE-guarded UPDATE closing both kinds. The WARNING is still logged
  once per episode. `FeedbackStore.record_diagnostic_recovery` gained the
  already-closed guard its fault-side twin had, so the repeat writes this
  implies match no row, and `record_diagnostic_recoveries` closes both kinds
  in one statement. Four latches and #880's eviction fallback are deleted with
  it, net −326 lines.

  Under peers configured *differently* — one suspending via the scale gate,
  one pinning `min_score` — the row now tracks the newest observation and
  oscillates, so the gated peer can read a `mms doctor` FAIL its own suspended
  filter does not justify. That trade is deliberate: `surfacing_faults` is
  keyed `(server, tool, kind)` with no process column (the fault rows have
  always behaved this way), and it ends the unbounded failure where a
  mismatching process was silenced for the whole retention window. Making both
  verdicts right at once needs per-process ownership in the schema.

  **Behavior change**: the counts under "score-scale diagnostics" in
  `mms stats` (and `surfacing.diagnostics` in `--json`) now count
  below-threshold observations rather than episodes — the same meaning the
  pipeline-fault counts above them already had. `mms doctor` only tests
  whether an episode is open and is unaffected.

- **The score-scale tripwire maps are bounded** (#943, issue #880).
  `SurfacingEngine`
  caps its surfaced-id, boost-dedup and cache-invalidation maps at 10k, and a
  comment claimed the five `(server, tool)`-keyed score-scale maps needed no
  cap because they were "naturally bounded by the configured upstream tool
  set". Both halves were wrong. There is no configured tool set: keys come
  from the upstream-advertised `tools/list` catalogue, which #917 rebuilds on
  every reconnect, and on the hook/daemon path from the client-supplied
  host-native tool name. And each map sheds a key only on a later observation
  of that same key — `_score_scale_mismatch_recovery_pending` only on one whose
  durable recovery UPDATE succeeds, impossible for a trackerless engine, which
  is exactly the hook/daemon configuration — so a tool that is advertised,
  observed once and never called again never left any of them. All five now
  share the existing `_fifo_prune` policy through one seam,
  `_prune_score_scale_maps`, run from `_observe_score_scale`'s `finally` so
  every early return still prunes.

  Eviction must not cost a *wrong* diagnostic: those in-memory latches are what
  tell a healthy observation to close the durable `score_scale_mismatch`
  episode, and an evicted key would otherwise keep `mms doctor` FAILing for the
  full 7-day window on a tool that had recovered. So once one of the two
  mismatch maps has actually dropped a key, a healthy observation writes that
  recovery too, and `_score_scale_recovery_persisted` now means "this key's
  recoveries are durably settled" — armed on the AND of the writes attempted,
  so any failure leaves it open and the next healthy observation retries, with
  no dependence on bookkeeping that could itself be evicted in between. The
  recovery is a WHERE-guarded UPDATE against that key's own row, written on
  that key's own healthy evidence, so a key with no open episode costs one
  no-op statement. Nothing evicts below 10k keys, so an ordinary deployment's
  write pattern is unchanged.

  **Behavior change**: past 10k distinct `(server, tool)` keys in one process,
  the oldest half of the score-scale state is forgotten instead of retained.
  The remaining cost of evicting a key is one repeated WARNING, one redundant
  no-op UPDATE, or a heuristic streak counter that restarts its 5-observation
  window.

- **The feedback stores no longer carry a retention default that contradicts
  the config** (#942, issue #876). `CompressionFeedbackStore` / `ProgressiveReadsStore` and
  their trackers defaulted `retention_days` to `0` — never purge — while
  `CompressionFeedbackConfig` / `ProgressiveReadsConfig` default to 90 days.
  The daemon always passed the configured value, so the shipped purge was
  correct; the risk was a *new* call site silently inheriting "keep forever",
  and one already had: `mms tune` opened the feedback store bare, directly
  under a comment explaining why the sibling `MetricsStore` must not do that.
  `retention_days` is now a required keyword-only argument, so every caller
  states its intent, and `mms tune` passes the configured value: it opens the
  stores read-write and runs the server's startup steps by design (its
  docstring says so, and the metrics store already carried its configured cap
  there for the same reason), so the feedback store would otherwise be the one
  place that keeps rows the config asked to drop. The
  `docs/configuration.md` full example's
  `retention_days: 90` for both blocks is now pinned against the models by
  `test_docs_sync.py`, which previously claimed to cover every `ProxyConfig`
  sub-block but checked only `cache` and `toolgraph`.

  **Behavior change**: `mms tune` now purges compression-feedback rows older
  than the configured `compression_feedback.retention_days` when it opens that
  store, where it previously opened it bare — always at `0`, which disables the
  purge — and kept them forever. It is the same purge the daemon has always run
  at startup, with the same value and the same SQL, and a configured `0` still
  disables it. It is the only feedback store the command opens, and it opens it only
  when a proxy-metrics database exists and the feedback file itself exists, so
  a run that finds neither deletes nothing. The proxy and the daemon are
  unaffected. A caller that omits `retention_days` now raises `TypeError`,
  which cannot happen at any shipped call site.

- **A policy bundle's identity is published only once its decisions bind**
  (#941, issue #940). Bundle adoption assigned the new snapshot, stamp, digest, instance id
  and generation before calling the bind, which is deliberately outside the
  artifact-reject barrier: a binding bug is not an invalid bundle. But a bind
  that raised then left `stm_proxy_health` reporting the new artifact over the
  previous bundle's decisions — and settled there, because the matching stamp
  meant every later refresh took the same-stamp path, which rebinds only when
  the live catalog revision has moved. Adoption now binds first and publishes
  the identity second, so a failed bind changes nothing at all and the
  unchanged stamp makes the next refresh retry it.

- **A switch to a policy bundle no longer reports the retired consult's cache
  provenance** (#939, issue #919). `from_cache` records whether *this* session's stdio
  consult verdict was served from the #494 consult cache, and it was cleared
  only by the shared verdict reset. Successful bundle adoption was the one
  verdict-adoption path that did not go through that reset — it overwrote the
  owner, generation, digest and degraded flags in place — so a live
  `stdio` → `bundle` switch after a cached consult left the flag set, and
  `stm_proxy_health` rendered a freshly read bundle as being served "from
  cache". Bundle adoption now drops the retired source's provenance once the
  new decisions are bound, through the same helper the verdict reset uses so
  the two paths share one enumeration.

  **Behavior change**: reporting only, and only in `stm_proxy_health`. A bundle
  read live no longer inherits the retired stdio consult's ", from cache" note,
  so the field reports the current source's provenance. The enforcement verdict
  was the bundle's and was already correct; the field exists precisely to
  answer "is this decision current?".

- **H3 groups by the strategy AUTO chose, not the label the call ended on**
  (#938, issue #937). The dominance share grouped by `compression_strategy`, which records
  the path a call *took*: `ProxyManager`'s degradation paths rewrite it — the
  ratio-guard ladder, the LLM-compression fallbacks, and the store-error
  degradations alike (`hybrid→progressive_fallback`,
  `llm_summary→timeout_fallback`, `X→passthrough_on_error`, …) — so one
  strategy that sometimes degrades was
  counted as two or more. Ten calls that all ran `hybrid`, four of them
  degraded, read as `6/10 = 60%`, missed `STRATEGY_PIN_THRESHOLD` and left H3
  silent for a tool AUTO had decided identically every time. The suppression
  scaled with the degradation rate — a tool degrading 20% or more of its
  calls could never be recommended a pin, however consistent it was (the gate
  is a strict `> 0.80`, so an exactly-20% rate was suppressed too). It
  predates #931 and #933, which changed the population the share is over but
  not the key it groups by.

  `get_tool_profiles` now reads the label up to its first `→`. An undegraded
  call records a bare strategy, and every site that writes a degradation label
  spells it `<base>→<suffix>` with a single `CompressionStrategy` value as the
  base — the convention `get_progressive_degradations` already matches on — so the
  fold recovers what AUTO selected without a schema change, and the share and
  its volume gate keep counting the same population. Every label the ladder
  writes therefore folds to a settable value; `SETTABLE_STRATEGIES` remains the
  last word, since `MetricsStore.record` accepts any string a writer hands it,
  and it now guards a base the fold did not anticipate rather than the fallback
  labels themselves.

  **Behavior change**: a tool whose AUTO calls consistently choose the same
  settable base can now be recommended that pin even when every one of those
  calls degrades, where it previously received nothing. The gates are the ones
  that already applied, unchanged: `MEDIUM_CONFIDENCE_CALLS` resolutions, a
  share strictly above `STRATEGY_PIN_THRESHOLD`, a settable non-`none` base,
  and a tool still configured `auto`.

  This re-adjudicates #932, which read the fallback label as a value no config
  accepts and suppressed the advice — right about the label, wrong about the
  tool. A pin skips the detection step, not the ladder: the ratio guard still
  runs and still degrades under it, so the pinned tool's compression outcome is
  what it is today for the same response. What the pin does change is the
  compression cache fingerprint and the provenance a row records: it can cost
  a one-time cache miss, which re-invokes the upstream, but it does not change
  the selected path or the ladder. And the most consistent tool there is was
  the one being denied the pin. The reason is phrased as a selection (*"AUTO
  chose hybrid on 10 of 10 calls it resolved"*) because that is what the count
  now attests.

- **The strategy pin is measured on AUTO's own calls** (#936, issue #933). H3
  recommends
  pinning a strategy *"to skip detection overhead"* — advice that presumes the
  calls it counted were AUTO calls, resolved per response. The column it read
  cannot support that: `compression_strategy` records the strategy a call ran
  under, with AUTO already resolved, and keeps no trace of who chose it. The
  heuristic's only check was the strategy the tool runs under *now*, so a tool
  whose `compression` changed inside the window had its old configuration's
  calls attributed to the new one. Nine calls made while a tool was pinned to
  `hybrid`, then switched to `auto` with its one AUTO call resolving
  `truncate`, read as *"9 of 10 … ran hybrid (90.0%)"* and recommended pinning
  the one strategy AUTO had never selected.

  Provenance is now recorded rather than inferred. `CallMetrics` carries
  `strategy_auto_selected`, set where `auto_select_strategy` actually runs —
  the one place the distinction survives, since resolving AUTO overwrites the
  strategy — and `proxy_metrics` gains a nullable column for it. Nullable
  deliberately: `NOT NULL DEFAULT 0` would backfill every existing row as "not
  AUTO-selected", a claim about calls the column was not there to observe.
  NULL is unknown provenance, and the tuner excludes it with an equality test
  rather than counting it as either answer. Pre-migration rows, and `mms hook`
  rows, which never run the selector, read that way.

  H3's share, its volume gate and the confidence label it contributes to all
  move to that narrowed population together — the same discipline #928 needed
  one level up, where a gate and a measurement over two different populations
  is exactly what went wrong. The reason states what the rows attest, which is
  which calls AUTO decided and what it chose on them: *"AUTO chose hybrid on 9
  of 10 calls it resolved (90.0%)"* — the grouping key is the strategy the call
  started on, per the #937 entry above. The config check stays as the
  mirror case: the rows say AUTO ran, the config says whether it still does.

  **Behavior change**: no `compression` pin until at least
  `MEDIUM_CONFIDENCE_CALLS` calls have been recorded whose strategy AUTO chose,
  so an existing deployment gets no strategy advice for a tool until that many
  such calls accumulate after upgrading — every row already on disk has no
  provenance and is excluded. The three `get_tool_profiles` strategy keys are
  renamed to the population they now describe: `dominant_strategy`,
  `dominant_strategy_count` and `strategy_count` become
  `auto_dominant_strategy`, `auto_dominant_strategy_count` and
  `auto_strategy_count`, with `ToolProfile.dominant_strategy_share` becoming
  `auto_dominant_strategy_share`. `proxy_metrics` gains
  `strategy_auto_selected`; the migration is additive and older databases pick
  it up on the next open.

- **A recommendation's confidence follows the rows its heuristics measured**
  (#935, issue #934). The label is one word over every action in a `TuningRecommendation`,
  and it was read from `call_count` — the calls in the window — while two of
  the four heuristics rest on far narrower populations, so it could state
  `high` on a number taken from a single observation.

  H2 fires on `avg_ratio`, which the store averages only over rows with
  `cleaned_chars > 0 AND is_error = 0`. One such row among 24 errors reported
  *"high | avg ratio 0.99 — responses nearly always fit"*: an average over one
  response, labelled from 25 rows that contributed nothing to it. H4 fires on
  three feedback reports and reports the feedback kind, but three reports
  against 25 calls read as `high` as well. #931 narrowed the label for H3 and
  left these two, naming them; this closes the class.

  The rule is now stated once and holds for all four: the label is the
  smallest population any emitted action rests on — the weakest link, since
  one label speaks for every action under it — and a heuristic that narrows it
  also states its population in its reason, so the report says what the number
  is over instead of leaving the label to carry it alone. H2's reason gains
  `over N of M calls`; H3's and H4's already carried their counts. The
  thresholds are shared rather than split per kind: the label answers the same
  question in each case — how much the stated number carries — and a label
  that over-trusts a signal is the costlier of the two mistakes for advice
  `mms tune --apply` writes into a config.

  **Behavior change**: an H2-only recommendation is labelled from the calls
  `avg_ratio` averages, and an H4-only one from `feedback_count`, so the same
  data can now read `low` where it read `high`; a recommendation combining
  heuristics takes the lowest. H2's reason states the two counts.
  `get_tool_profiles` dicts gain `ratio_count`; the addition is additive and
  no existing key changes.

- **The strategy pin is gated on the share it claims to have measured** (#931,
  issues #928 and #932).
  `STRATEGY_PIN_THRESHOLD = 0.80` is documented as the fraction one strategy
  must dominate above before H3 recommends pinning it, but it was never
  compared against anything — it was interpolated into the recommendation's
  reason and nowhere else. H3 gated on the dominant label merely existing, so
  with 7 of 12 calls resolving `hybrid` it told the operator *"AUTO resolves to
  hybrid in >80% of calls"* and pinning it would have sent the other 42%
  through the wrong strategy. The number justifying the edit was one the code
  never took.

  It could not gate on a share, because none was carried: the metrics query
  picked the dominant strategy with `ORDER BY COUNT(*) DESC LIMIT 1` and
  returned the label alone, making it a plurality winner rather than a
  dominance measurement. `get_tool_profiles` now returns that count alongside
  the label, plus the denominator, and `ToolProfile.dominant_strategy_share`
  computes the fraction in the one place both the gate and the reason read.

  The denominator is the calls with a recorded strategy, not `call_count`: a
  call that recorded none — every error path, and the success paths that bypass
  compression — can never be in the numerator, so counting it below would
  withhold a pin the recorded calls do support. Both counts come from a single
  statement, so they share one SQLite snapshot; read from two, a concurrent
  writer could pair a numerator with a smaller denominator and yield a share
  above 1.0. The volume gate counts that same population, since one recorded
  call among nine without carries a 100% share on a single observation, and so
  does the confidence label of any recommendation H3 contributes to. H2 and H4
  rest on narrower populations of their own and still label off `call_count`;
  that is untouched here and tracked as #934.

  Two further things the recommendation now checks, both of which made it
  advice an operator could not act on. A dominant label outside
  `CompressionStrategy` is skipped, since no `compression` key accepts one —
  which at the time meant the degradation labels a call records when the ladder
  rewrites it (`hybrid→progressive_fallback`); the #937 entry above then moved
  the grouping onto the label's base, so what that check now catches is a base
  no config accepts rather than the fallback labels themselves. And the reason
  carries the counts, not a rounded percentage alone: 81 of 101 clears the
  strict gate but renders as `80%`, which would have re-opened the same
  gate-versus-text gap. It no longer attributes the rows to AUTO either — the
  column records the strategy a call ran under, not whether AUTO chose it, so a
  tool switched to `auto` an hour ago has a window full of rows AUTO never saw.

  **Behavior change**: H3 no longer recommends a `compression` pin for a tool
  whose dominant strategy holds 80% or less of its calls with a recorded
  strategy (the threshold is a floor to exceed, matching its documented
  wording), whose calls with a recorded strategy number fewer than
  `MEDIUM_CONFIDENCE_CALLS`, or whose dominant label is not a settable
  strategy. The reason states the measured counts and share instead of a fixed
  `>80%` claim, and a recommendation H3 contributes to is labelled from that
  same population.
  `get_tool_profiles` dicts gain `dominant_strategy_count` and
  `strategy_count`; the addition is additive and no existing key changes.

- **The credential scan covers the whole advertised surface** (#930, issue
  #894). The
  `sensitive_metadata` gate exists so that no secret-class string reaches the
  client's context through `tools/list`, but it read only the description (raw
  and advertised) and the input schema. Everything else a successful
  registration serves was unscanned: the composed `name` (the upstream's raw
  name, embedded verbatim — and MCP's name charset admits the prefix-anchored
  token patterns) and the forwarded `annotations` / `outputSchema` / `_meta`.
  All of them are scanned now, every text separately so a pattern cannot bridge
  two fields, with `annotations` taken in the tagged form registration sends —
  the server name is prepended to a non-empty `title`, so a credential-shaped
  server name is caught exactly where it would actually reach the client, and a
  server whose name merely looks that way does not hide its annotation-less
  tools.

  Each structured field (the schemas, `annotations`, `_meta`) contributes two
  kinds of text: its JSON serialization, which the quoted-key patterns need,
  and every decoded string inside it. `json.dumps` escapes a newline to a
  literal `\n` while the credential labels match on real whitespace before
  their `:`, so `{"note": "api_key\n: …"}` scanned clean while the client
  received the decoded text.

  Those fields are rendered as state, not as prose. `str(value)` and a
  `json.dumps(default=str)` hook both handed the rendering decision to the
  object being scanned, so a benign-looking `__str__` cleared the very field
  the client then received in full. A pydantic model is dumped through the
  unbound `BaseModel.model_dump`, so an instance override decides only what the
  gate sees and never what MCP sends; any other pydantic object is refused,
  since a `field_serializer` can put on the wire what no attribute holds; and
  anything embedded inside a field that is not plain JSON fails that field
  closed, because its wire form comes from a serializer this gate does not run.
  A value it cannot read is one it cannot clear. The exception barrier now
  covers the attribute lookup too: a raising `model_dump` property used to
  abort the whole filter pass.

  **Behavior change**: a tool that reaches the signal rule — one no config,
  structural, or duplicate-name rule already withheld — and matches a
  credential pattern in any of those fields is now withheld under the `strict`
  exposure profile and demoted under `review`, as one matching in its
  description already was. `explore` is unaffected — it never consults this
  signal.

- **The tuner measures a tool's strategy and budget the way a call resolves
  them** (#927, issue #926). Both of its config lookups stopped one level short of the
  runtime resolution, and both turned that into advice an operator could act on
  to no effect or to harm:

  `_current_strategy` read per-tool override → per-server `compression` and
  stopped, so a server omitting the key looked like `auto` even under a global
  `default_compression`. H3 gates on exactly that value, so an operator who had
  pinned `selective` globally was told to pin `selective`, reasoned as "AUTO
  resolves to selective in >80% of calls" — a claim about their configuration
  that was not true, since calls were never running `auto`.

  `_current_max_chars` read the nominal `max_result_chars`, missing both the
  model-aware global a server's default defers to and any token budget. Against
  a global `default_max_result_chars: 16000` it saw 8000, so H1 could
  "increase" the budget to 14400 — a cut — and H2 "reduce" one to more than it
  was. Where a *per-tool* `max_result_tokens` is set it outranks the per-tool
  `max_result_chars` that `mms tune --apply` writes, so every heuristic that
  recommends that field — H1, H2 and H4's `missing_example` branch — now stays
  quiet there rather than advise an edit with no effect. A server-level token
  budget does not suppress them: the per-tool write clears it.

  Root cause is the one #924 fixed for the advertisement: each reader carried
  its own copy of the precedence, and the tuner's copies each omitted the last
  step. `effective_compression`, `effective_compression_pair` and
  `effective_max_result_chars` now live in `proxy/config.py`, beside the models
  they read, and the proxy manager, the tuner, and the `mms doctor` / `mms
  config` Ollama-dependency check resolve through them — the CLI's copy was
  correct but was the third one. Moving them out of the manager is what lets
  the tuner share them without importing it.

  H3 has a second, unrelated defect that this does not address: it never
  compares against `STRATEGY_PIN_THRESHOLD` at all, because the metrics query
  drops the dominant strategy's count. #928 — fixed separately, in this same
  release; see the entry above.

  **Behavior change**: only the tuner's output. No `compression` pin action is
  recommended for a tool whose strategy is already fixed by
  `default_compression`, and budget advice is measured against the effective
  budget, so an existing recommendation may change or disappear.

- **A global-only `default_compression` now advertises its convention suffix**
  (#925, issue #924). Calls resolve compression through the global default when a
  server omits the `compression` key (#292), but the advertisement read the
  per-server field alone — which is `auto` for exactly that configuration, and
  `auto` emits no suffix. An operator who configured compression globally got
  `selective`, `progressive` or `hybrid` responses described as if they were
  ordinary text. Such a response usually carries an inline hint of its own, so
  what was missing is the part that arrives *before* the call: the description
  is what a client reads when deciding whether and how to call a tool, and it
  described a retrieval-bearing response as a plain one. The two paths
  disagreed because each carried its own copy of the resolution rule; one
  function now holds it, and all three readers in the proxy manager — the call
  path, the advertisement, and the #610 privacy warning — resolve through it.
  Two copies outside that module remained at the time, one of them wrong in its
  own way; #926 above folds them in and moves the function to
  `proxy/config.py`.

  **Behavior change**: in two parts. For the three strategies that carry a
  suffix at all — `selective`, `progressive`, and `hybrid` under its default
  `tail_mode: "toc"`, a `truncate` tail being self-contained — such upstreams
  gain it whenever it fits the effective description budget, costing upstream
  text since the suffix wins that budget; where it cannot fit, #893's
  whole-suffix drop still applies and nothing is advertised. And because the
  suffix predicts what a *call* will do, it is now resolved from the live
  config at each advertisement rebuild rather than the connect-time snapshot:
  an edit to `compression`, `hybrid`, or a per-tool override of either reaches
  a client at the next rebuild instead of requiring a reconnect. That second
  part applies to servers that set `compression` themselves too; the
  advertisement they produce for an unedited config is unchanged, as it is for
  deployments leaving the global at `auto`. Every other advertised-metadata
  field keeps the lifetime `docs/configuration.md` documents.

  `auto` still advertises no suffix. It picks a strategy per response and can
  select `hybrid`, whose default `tail_mode: "toc"` needs retrieval, so no
  static description is accurate for every call; that instruction rides the
  response instead.

- **`max_description_chars` is now an exact cap on the client-visible
  description** (#921, issue #893). It read as a cap but did not bound the string
  that reached the client, three ways that compound: truncation appended its ellipsis *after* slicing (+3),
  the convention-suffix budget floored at 40 regardless of the configured
  value, and registration prepended `[proxied] ` (+10) after all budgeting — so
  a configured 60 could advertise 97 characters. For a client that resends tool
  definitions with each request, that overshoot is a recurring token cost the
  knob claimed to bound. Every fixed cost now comes out of the budget, and the
  invariant is pinned where it is real: on the description a real
  `ClientSession` decodes from `tools/list`, swept across five caps and four
  compression strategies.

  **Behavior change**: the budget for upstream text narrows, and long
  descriptions can get shorter. At the default 200 the narrowing is the 10
  characters the prefix now costs, rising to 13 for a suffix-free description
  that also spends an ellipsis truncation previously appended on top; with a
  convention suffix it stays 10, because the old path already reserved three
  characters for that ellipsis. Those are budget reductions, not guaranteed
  shortening: a description that already fits the narrowed window is untouched,
  and a truncated one
  is unchanged whenever both windows land on the same boundary. Where the
  visible length does move it can move by much more, because truncation prefers
  a sentence boundary and a narrower window can fall back to a much earlier one
  — a description that advertised 204 characters can now advertise 79. The
  convention suffix — the hint naming the follow-up tool — wins over upstream
  text when it fits, and is now **dropped whole** at a cap too small to hold it
  (below 54 for `selective`); previously it was appended whole and simply
  overflowed the cap. The compressed response envelope still
  carries the follow-up instructions. `max_description_chars` also gains a
  floor of 32 at both the global and per-server level (was `> 0`); 32 is a
  usability choice rather than the arithmetic minimum, which is 10 — the length
  of the prefix — and a config below the floor now fails loud at load.

  The cap describes what registration produces. The global setting is read
  live but applied only where a tool is advertised, so it takes effect on the
  next registration — a restart, or an upstream catalogue change. The
  per-server setting is read from the connect-time snapshot, so it takes effect
  when that upstream next connects; a `tools/list_changed` refresh replaces the
  catalogue but not the config it is advertised under.

- **A mid-session upstream catalogue change now re-decides exposure instead of
  being ignored** (#920, issue #917). The exposure filter's verdict was registered exactly
  once, at startup, while an upstream can replace its catalogue at any time —
  on a reconnect, or by sending `tools/list_changed`. Both swapped
  `conn.tools` and stopped there, so a tool that only *then* earned a
  rejection kept the advertisement it already had, and one that became
  eligible never got registered. The gap was general to every rule in the
  filter, and worst for `task_required` (#892), where the client is left
  holding a tool it can see and can never successfully call. Health said as
  much and nobody could act on it: `stm_proxy_health` counted a live
  `tools` against an `advertised_tools` frozen at startup, and the two
  silently diverged.

  **Behavior change**: a catalogue change now re-runs the filter and
  reconciles the registration — withdrawing tools that lost eligibility,
  registering ones that gained it, and re-registering a survivor whose
  advertised metadata moved so the registry cannot describe a different tool
  than ranking and telemetry do. Clients are told to re-list (a
  `notifications/tools/list_changed` on the subscription bus, the seam that
  works from the background task a catalogue change arrives on), since
  re-advertising to a client that never re-lists would be half a fix.
  Ownership from #891/#908 is unchanged and is the constraint the reconcile
  respects: only names this lifespan actually claimed are removed, every claim
  goes back through the same probe, and a name an embedding host owns keeps
  being declined rather than stolen. Teardown still removes exactly what is
  owned — that set is simply no longer frozen at startup.

  The manager still registers nothing itself; it announces, and the lifespan
  that owns the registry reacts (`ProxyManager.set_advertisement_listener`). A
  library caller that never sets a listener keeps the previous behavior. A
  failed re-advertisement is contained and logged: the cost is a stale tool
  list, where an escaping error would leave the reconnect or refresh that
  triggered it half-applied.

  Two limits worth stating. Only clients that negotiated the 2026-07-28
  revision and opened a `subscriptions/listen` stream get the notification —
  `MCPServer.run` exposes no `NotificationOptions`, so on the legacy protocol
  the capability is not advertised and such a client keeps its list until it
  re-lists; what it can no longer do is call a tool the reconcile actually
  removed, because the registry is already correct. (A removal the SDK refuses
  is the one exception — the tool stays installed and stays owned, so teardown
  still removes it, rather than being silently disowned.) And with the `toolgraph` policy gateway on its
  default `stdio` source, the consult still runs once at startup, so a tool an
  upstream adds afterwards has no graph verdict: rather than let
  re-advertisement expose it as though the graph had approved it, it gets a new
  `toolgraph_unconsulted` reject reason, which rides the same profile ladder as
  every other `toolgraph_*` code — `strict` withholds it, `review` advertises
  it with a risk penalty, `explore` ignores it (#918 tracks re-consulting
  instead). Bundle mode rebinds its decisions against the live
  catalogue on every refresh, so it has no unconsulted state of its own — and
  a live switch from `stdio` to `bundle` retires the old coverage with the
  rest of that source's verdict.

- **Tools that only run as async tasks are withheld instead of advertised
  unusable** (#916, issue #892). MCP revision 2025-11-25 added `Tool.execution`
  (`taskSupport: "forbidden" | "optional" | "required"`), which the pinned SDK
  models and the proxy dropped on the floor. For a `required` upstream tool
  that was worse than a metadata gap: the re-advertised tool looked like an
  ordinary synchronous one, while the proxy's handler and its upstream call
  path have no task bridging at all, so every call against it failed on a
  promise the advertisement had made.

  **Behavior change**: such a tool is now withheld at eligibility time under a
  new `task_required` reject reason, so selection telemetry records why it is
  missing instead of the client holding a broken advertisement. (The relevance
  ranker scores only the eligible set, so it drops the tool; `stm_proxy_health`
  goes on counting it as discovered, just no longer as advertised.) The rule is
  structural, applying in every exposure profile like `name_overflow`: the failure is certain rather
  than heuristic, so there is nothing for `review` to observe, and advertising
  it there would only accrue guaranteed failures against the tool's own health.
  A `taskSupport: "optional"` tool keeps being advertised and stays callable,
  deliberately *without* `execution` — the synchronous downgrade the proxy can
  actually serve, now stated in the contract and pinned end to end (an
  optional-task upstream carried through registration to a real client, which
  decodes a tool with no `execution` and calls it normally) rather than
  resting on an
  accident of the field never having been copied. `forbidden`
  and an absent `execution` are unchanged. Forwarding `execution` verbatim was
  never an option: it would advertise task support nothing here can bridge.

- **Health, ranking and selection telemetry no longer count a tool the server
  could not register** (#909, issue #908). Exposure is decided — and snapshotted into
  `_advertised_*` — inside `get_proxy_tools()`, which necessarily runs before
  the caller has tried to register anything. Registration can still decline a
  name: `add_tool` raising for any reason, or the prefixed name already
  belonging to a tool an embedding host registered (the case #891 added). Those
  declines left the snapshot describing a tool absent from `tools/list` —
  `stm_proxy_health` counted it in the per-upstream `advertised_tools`, the
  relevance ranker scored its description and schema, and selection telemetry
  recorded it as a candidate the model chose from. For the collision case the
  mismatch was not just a count: the callable reachable under that name was the
  host's tool while the snapshot described the upstream proxy tool.

  The lifespan now hands the names it registered back to the manager, which
  narrows the snapshot to them. A declined name is recorded as a
  `registration_declined` reject rather than silently vanishing, so it stays
  visible as a withhold in the same place every other withhold appears. The
  reason code is additive to the selection log's closed vocabulary, and it is
  the only one that is not an exposure decision — the tool passed every gate
  and the registration layer declined it. The narrowing applies to the snapshot as it
  stands; a caller that re-derives the advertisement afterwards rebuilds all of
  it from a fresh filter verdict and must narrow again. The bundled server
  advertises once at startup, so this only concerns library use.

- **Server shutdown unregisters the tools it registered, not the ones it would
  advertise now** (#907, issue #891). The lifespan registered one `get_proxy_tools()` pass
  and, at teardown, called `get_proxy_tools()` a second time and removed *that*
  result. That call is a live re-derivation, so any catalog movement during the
  session made the two disagree: a tool an upstream withdrew via
  `tools/list_changed` stayed registered on the server, and a tool that appeared
  after startup produced a removal for a name never registered — the resulting
  error was discarded by a catch-all `except Exception: pass`, so neither was
  visible. A toolgraph bundle republished or failing under the STRICT profile
  mid-session could shrink the teardown set to nothing and remove nothing at
  all. The registration loop now records the prefixed names it took ownership of
  and teardown removes exactly those.

  Two consequences follow from dropping the second pass. That call was the only
  statement in the cleanup block sitting outside a guard, so anything it raised
  skipped `proxy_manager.stop()` and every later resource release; the path no
  longer exists. And because each pass rewrites the advertisement snapshot that
  `stm_proxy_health` reports per upstream and the relevance ranker scores
  against, a divergent teardown pass used to redefine "this session's
  advertisement" during shutdown; the snapshot now stays as the startup
  advertisement left it. (That snapshot records what passed exposure filtering,
  which is not the same set as what the server registered — a candidate the
  registration step then declines still counts toward it. That divergence
  was fixed separately in #908.)

  Registration also stops claiming a name that was already taken. The MCP SDK
  treats a duplicate `add_tool` as a successful no-op — it returns the existing
  tool rather than inserting the new handler — so the proxy previously
  overwrote that tool's schema and then deleted it at teardown. It now leaves
  the existing tool untouched and logs a warning. Removal failures are logged
  at debug level instead of discarded.

- **An edit to `extraction` now reaches the extractor, not just the stage
  around it** (#903, issue #890). `ProxyManager` built its `FactExtractor` once and kept
  that instance for the life of the process. After a hot reload of
  `stm_proxy.json`, the stage gate and the config the extracted facts were
  stored under both moved to the new generation, while the extractor itself
  kept running the old `strategy`, provider, `model`, `max_facts` and input
  limits. An operator editing `extraction.provider` therefore saw the
  enable/disable flag take effect and the behavior it names silently not —
  worse than either extreme, because the config appeared live. The instance now
  carries the block it was built from and is rebuilt when the two diverge,
  matching the two sibling caches on the same class that already worked this
  way (the relevance scorer and the selective compressor).

  The replacement is built before the slot is touched, so a construction
  failure leaves the working extractor installed, open, and stamped with its
  own config — the next call retries rather than fast-pathing onto a closed
  instance. The superseded one is then drained and closed, releasing its HTTP
  transport only once its in-flight LLM calls have finished (#867). That close
  is awaited after the build lock is released, so a concurrent request sees the
  replacement immediately instead of queueing behind another caller's shutdown;
  since it runs unlocked, the manager keeps a reference to every instance whose
  close has not completed and `stop()` closes what is left, so a cancelled or
  failed teardown cannot strand a transport. A caller still holding an old
  reference keeps working: its gate is closed, so extraction falls back to the
  local heuristic rather than crossing the provider boundary on a torn-down
  client.

  **Behavior change**: `extraction` edits take effect without a restart, from
  the next lookup that observes them. Two costs come with that. The task that
  observes the change absorbs the drain of the instance it replaces — normally
  one drain, bounded by that instance's in-flight calls' own
  `llm_timeout_seconds` plus a two-second grace, and more only when an earlier
  close failed or was cancelled and is being retried alongside it. With the
  default `extraction.background: true` that task is a background one, not the
  tool-response path. And the rebuild check reads the live config once per
  extraction rather than only on the first, which is one additional `stat()`
  on the config file per extracting request.

- **Pending eviction no longer discards a key just handed to a client** (#902,
  issue #901). `SQLitePendingStore.evict_oldest` ranked rows by `created_at`,
  which is a wall-clock reading standing in for the order the operations
  actually happened in. It fails as a stand-in twice over. Rows written inside
  one clock tick carry the same value, and SQLite leaves the order among equal
  keys unspecified, so which rows survived a trim was arbitrary — and the loser
  could be the selection a compress had just returned, handing a client a key
  that reported `not found or expired` on first use. `max_pending` is small by
  default, so a burst of compressions against one store is enough; no config
  change or restart is involved, and #900's Windows CI run reproduced it. The
  wall clock can also step *backward* — an NTP correction, or a shared store
  whose writers' clocks disagree — which ranks a later write as the older row
  even with a tiebreak behind the timestamp.

  Rows now carry an explicit `seq`, taken fresh on every `put` and every
  `touch`, and eviction ranks on that instead of on the clock. `created_at`
  still drives `evict_expired`, which asks about age rather than order. Ranking
  had to be a narrow column rather than the row's own position: progressive
  keeps an entire response body in the same row and `read_more` touches it once
  per chunk, so re-ranking by rewriting the row would rewrite the whole response
  on every chunk — 3956 ms against 461 ms for a 2 MB response read in 4 KB
  chunks. The two
  backends now express the same operation order, and the `PendingStore` protocol
  states that contract in relative-recency terms; the backends keep different
  clocks, so their timestamps were never comparable to begin with.

  The column is added in place on first open, seeded from each row's existing
  insertion order, so existing databases upgrade without losing rows or their
  order. Detection is by column presence rather than a schema version, since
  this file is shared and a version pragma belongs to the database rather than
  to one component's table (#797). The column is checked twice: cheaply and
  without a lock first, so that every open after the migration — including the
  read-only probes `select_chunks` and `read_more` make — stays a reader; then
  again under `BEGIN IMMEDIATE` when that first check finds work, since another
  process may have migrated the file while this one waited for the lock. The
  `ALTER` and the backfill share that transaction, so no write can land between
  them and have its rank overwritten. One transitional wrinkle, bounded by
  the entry type's configured TTL — 300 s for a selection, 1800 s for a
  progressive read, both configurable: a row written and last read *before* this
  upgrade is seeded from when it was written, since the old in-place `touch`
  left no trace of the read to recover; it ranks correctly again after its next
  write or read.

  **Instances sharing a `pending_store_path` must be upgraded together.** The
  older code inserts positionally into five columns and the upgraded table has
  six, so its writes fail against a migrated file — the manager degrades those
  to a non-SELECTIVE strategy through its existing `sqlite3.Error` guard rather
  than failing the call. Reads and expiry from the older code keep working, so
  an upgrade strands no key that is already out, but a rolling upgrade leaves
  the not-yet-upgraded instances unable to publish new selections.

  The sibling trims in the metrics store, the response cache and the Toolgraph
  cache share the shape and are left alone — the caches do update timestamps in
  place on a hit, so they can tie, but a tie there loses an interchangeable
  cached row rather than a key promised to a caller.

  One consequent fix, in the shared SQLite tuning every store opens through:
  the `journal_mode=WAL` switch is now retried while another connection holds
  the file, and `busy_timeout` is set before it rather than after. SQLite does
  not run the busy handler for a `journal_mode` change, so it reports
  `database is locked` immediately — meaning two processes opening one store
  file at the same time could fail to start on a file that was busy for a
  millisecond. The migration transaction above widens that window enough to
  make it reproducible (3 of 8 runs of the new concurrent-opener test before
  the retry; 25 of 25 after), but the gap is not new to it. Only `SQLITE_BUSY`
  is retried, read from `sqlite_errorcode` rather than matched on the message,
  so a permanent failure such as a read-only file still surfaces at once. The
  wait is bounded by the caller's lock budget, which `tune_connection` now
  takes as an argument: `MetricsStore` deliberately fast-fails on a locked file
  and used to lower the timeout *after* tuning returned, which would have been
  after the wait it was meant to shorten.

  **Behavior change**: under `pending_store: "sqlite"`, every `max_pending`
  trim now follows the order selections were written or last read, replacing an
  order that tracked wall-clock timestamps (`evict_expired` still ages rows by
  the clock, as it should). That changes which rows survive in three cases:
  timestamps that tie (previously unspecified), timestamps that moved backward
  between two writes, and a store shared by writers whose clocks disagree.
  Instances sharing one store file must be upgraded together, as above.

- **A selection key minted off-thread lands in the generation the reader
  consults** (#900, issue #898). A SELECTIVE/HYBRID compress can run on a worker thread for
  as long as its embedding scorer takes, and `begin_use` (#628) only keeps that
  compressor ALIVE — not reachable. `stm_proxy_select_chunks` reads the
  manager's current slot, so a selective-config change landing mid-compress let
  the worker finish and write its selection into the retired store: the client
  got a key back and then `Selection key '…' not found or expired` when it used
  it. The key was never reachable. #889 fixed the request that DECIDES which
  store to use; this is the worker that had already decided.

  The write now resolves the live generation at put time rather than at start
  time. Two things make that resolution meaningful. The query-aware scoring pass
  moved AHEAD of the write, because an embedding scorer is a network round trip
  — the reason this compress is off-loaded at all — and publishing before it
  would resolve a generation and then sit through that entire call while a
  reload retired it. And the resolve, the put and the eviction all happen under
  a lock the rebuild and `stop()` also hold across their slot swap and the
  superseded close, so the target cannot be retired underneath a write in
  progress. Resolving under the lock and writing outside it is not equivalent
  and was tried: keeping the target open is not keeping it current, so a rebuild
  landing between the two put the key in a store the reader no longer consults
  and ran a superseded eviction policy over a shared path. The cost of holding
  the lock is that a reload on the event loop waits for one put and two eviction
  passes against a local SQLite file — bounded, and the same synchronous
  store-on-the-loop pattern every sibling write here already has (#879).

  `select_chunks`'s restart recovery (#583) takes that lock too. It is the third
  writer of the slot, filling it when no compress has run yet this process, and
  its standing argument for needing no lock — nothing awaits between its check
  and its assignment — only ever covered the event loop. With a worker thread
  now reading the same slot to pick its write target, an unguarded install could
  land between that read and the write. It builds outside the lock, then
  re-checks under it and installs only if the slot is still empty, closing the
  candidate that lost rather than leaking its connection.

  Eviction follows the same target, which closes the second half. `_evict`
  reads instance policy (`max_pending`, TTL) and applies it store-WIDE, so when
  two generations share one `pending_store_path` a compress that started before
  the swap ran a superseded policy over the live store and could delete the
  current generation's keys — a lowered `max_pending` in the old generation was
  enough. The current owner's policy is now the only one that runs. **Behavior
  change**: a TOC's `ttl_seconds_remaining` reports the TTL of the generation
  that will actually enforce it, which after a mid-compress reload is the new
  one rather than the value the retired instance was built with. A second
  **behavior change** comes from the reordering: a selection's TTL now starts
  after the scoring call rather than before it, so under a slow embedding
  endpoint the key lives its full TTL from the moment it exists instead of
  spending part of it waiting for the scorer. A scorer that raises now leaves no
  orphan key behind, where it previously stored one first. Keys minted BEFORE a
  swap into an in-memory store still die with their generation; only the SQLite
  backend survives a rebuild, unchanged from #583.

  What remains is a window this shape of fix cannot close: a reload landing
  after the write still strands the key the client is holding. What the
  reordering removed from that window is the scoring round trip — the long,
  network-bound part; what is left is the store write, its two eviction passes
  and building the TOC string. Closing it completely needs retired stores to
  stay readable until their keys expire, which is the lease lifecycle #890
  carries for the fact extractor.

  **Behavior change**: a table of contents reports the `ttl_seconds_remaining`
  of the generation that will actually enforce it, a selection's TTL starts
  after the scoring call rather than before it — so under a slow embedding
  endpoint the key lives its full TTL from the moment it exists — and a scorer
  that raises leaves no orphan key where it previously stored one first.

- **An unseeded loader with an unreadable config file answers, and honors
  `MEMTOMEM_STM_PROXY__*`** (#897). `ProxyConfigLoader.get()` returned `None`
  when nothing was cached and the first load failed, with the type error
  suppressed — every caller does attribute access on that result. It now
  returns a config. Which config matters: this class promises
  `env > file > defaults` and its missing-file branch honors that by rebuilding
  from the overlay, so returning bare defaults here would make the SAME
  environment mean different things depending on whether the file was absent
  (overrides applied) or unparseable (overrides silently gone) — and the case
  that drops them is the one where an operator has least reason to suspect it.
  The overlay is applied through the same `model_validate` the missing-file
  branch uses; an overlay that is itself invalid falls back to defaults with a
  WARNING rather than in silence. `_mtime` still does not advance, so the next
  `get()` retries the file. **Behavior change**: such a loader returns an
  env-applied config where it previously returned `None`, and an unusable
  overlay logs a WARNING. Not reachable from the proxied request path, which
  always seeds the loader; this is the contract for tooling and tests that
  construct a loader directly.

- **Toolgraph verdicts no longer outlive the config that produced them**
  (#899). Verdicts are persistent by design — built once, consulted by every
  later request — but nothing retired them when the configuration behind them
  went away, so two ordinary edits to `stm_proxy.json` left a tool denied under
  a rule the operator had already relaxed, until the next restart.

  Turning Toolgraph off left its verdicts enforcing. The refresh returned at the
  disabled gate with the bind maps intact and `get_proxy_tools()` kept handing
  them to the exposure filter, so a tool stayed withheld by a feature that was
  switched off. Retirement is now a single choke point, gated on which SOURCE
  owns the current state (`bundle` / `stdio` / none) rather than on which fields
  happen to be populated — both sources write the same fields and the refresh
  runs on every advertisement rebuild, so an inferred owner would have wiped a
  live stdio verdict once per rebuild. A failed bundle adoption no longer
  inherits a stdio consult's verdicts by relabelling them either.

  A `strict`-era withhold survived a move to `review`. `filter_tools` reads
  `withhold_all` profile-independently, so the relaxed profile kept advertising
  nothing and reporting a verdict no live config agreed with; fail-closed is
  `strict`'s rule alone, and a non-strict rejection now clears it.

  **Behavior change**: both are EXPOSURE state, which the call gate never
  consults — it returns early when Toolgraph is disabled, and review mode warns
  rather than raising. What they fix is `get_proxy_tools()` handing the filter
  verdicts nothing live stands behind, which matters at the next advertisement
  build. The advertisement is registered with the MCP server once in `start()`,
  so a tool withheld at startup is ABSENT rather than denied and becomes
  callable again only after a restart; dynamic re-registration with a
  `list_changed` notification is not implemented here. Enabling Toolgraph at
  runtime stays restart-bound for the same reason — the stdio consult runs only
  in `start()`, so a retired stdio verdict is stopped from enforcing, not
  re-consulted.

- **`mms selection replay` no longer crashes on, or silently trusts, an
  unreadable number** (#857, closes #856). Six fields on an admitted record
  were guarded by a type check and then coerced with `float()`, which the type
  does not make safe: `relevance_score`, `risk_penalty` and `final_score` in
  the parity block, and `latency_ms`, `retry_count` and `cost` on the
  execution record. A JSON integer literal is unbounded, so a large enough one
  raised `OverflowError`; and `json.loads` accepts the `NaN` literal, so a
  non-finite value passed the type check and travelled on. All six now go
  through one predicate, `finite_number` — the definition `finite_risk_score`
  (#852) already used for graph scores, lifted to `utils.numeric` and shared —
  and every present, non-null value it rejects is counted in a new
  `data_quality.unusable_numbers`.

  Two further gaps of the same shape are closed with it. Guarding the inputs
  does not bound the arithmetic that follows: the mean of two `1e308` samples
  is `1e308` and the median of `-1e308` and `1e308` is `0`, but summing and
  subtracting reached `inf` on the way to both. Each aggregate now keeps its
  accurate formula while that formula's intermediate value is finite — the
  digits an ordinary report shows are unchanged — and falls back only on
  overflow, the mean by normalizing on the largest magnitude and percentiles
  by interpolating as `low*(1-f) + high*f`. And `parity_mismatches` ships
  beside a new `parity_checked` denominator, because `0` mismatches otherwise
  reads as a clean bill of health even when nothing was checkable.

  **Behavior change**: as measured against the previous release. *A traceback
  becomes a report*: an oversized integer in any of the six fields. *A silent
  or unserializable result becomes an `invalid` report*, so the command exits
  1 where it exited 0. That covers every value in those fields that is not a
  real number — `NaN` and `Infinity`, and also a string, a boolean, an array
  or an object, which were previously ignored without a trace. Before, a
  `NaN` in one of the three score fields left a `status: ok` report whose
  `parity_mismatches: 0` meant "never checked", and a `NaN` in one of the
  three execution fields built a report whose aggregate was non-finite and
  whose `--json` failed with `Out of range float values are not JSON
  compliant`. The count is physical over the records the reader admits: it is
  taken as each supported record is read, before any join, deduplication or
  cohort check can abandon one, so a ranker-mismatched execution, a record
  dropped for a missing `selection_id`, and both halves of a conflicting pair
  all still report the values they hold that cannot be read — and a duplicated
  line reports them twice. It says nothing about lines the reader never
  admits, which are already counted as their own quality problem: an
  unparseable or oversized line, an unsupported `schema_version`, an unknown
  event, or an incomplete tail. It follows the same segments as the rest of
  the report, so `--active-only` excludes rotated files here too. An **absent
  or `null`** field is not affected: nothing to read is not
  the same as something unreadable, and `cost` is nullable in the writer's own
  shape. *An aggregate no longer overflows*: finite samples whose sum or
  difference exceeds the float limit now yield the representable answer
  instead of `inf`.

  Three sibling readers are fixed alongside. `aggregate_selection_log`, behind
  the `stm_selection_stats` MCP tool, collected its `latency_ms` sample
  through the identical pattern — raising `OverflowError` out of a path
  documented to treat an unreadable file like an absent one, and pooling
  `NaN` into its percentiles. A custom `--dataset` carrying an oversized
  `graph_risk_score` raised `OverflowError` past the CLI's error boundary
  instead of the `SelectionEvaluationError` every other invalid field in that
  file produces. And a baseline penalty could be non-finite: `ge=0` does not
  reject `Infinity`, so `toolgraph.risk_penalty_scale` could carry one into a
  report that then failed to serialize — the field now refuses it, and
  `evaluate_selection` rejects a non-finite or oversized baseline with
  `SelectionEvaluationError` rather than raising out of `float()`.

  Also fixes `safe_float`, the sibling helper this shares a module with: it
  documented itself as defending against untrusted external JSON while an
  oversized integer literal raised straight through its `except`. It now
  returns the caller's default, as it already did for every other
  unconvertible input — reachable from LLM output parsing and from surfacing's
  MCP client and daemon adapter.

  Not reachable from STM's own writer, which rounds real floats and records
  measured values; reachable from a hand-edited log, an older or third-party
  producer, or a future field that widens the range.

- **`mms selection replay` no longer crashes on a malformed `rank` or
  `candidate_tools`** (#855, closes #854). The evaluator counts a record whose
  shape does not hold in `invariant_violations` and keeps scanning, so one bad
  row cannot cost the whole report — but two sites coerced a field before
  validating it and escaped that path, and the CLI catches only
  `SelectionEvaluationError`, so the operator got a traceback instead. Both
  sites now validate first, and a `rank` reaches the metrics only when its
  whole entry holds. Not reachable from STM's own writer, which always stamps
  an integer rank and builds `candidate_tools` from prefixed names; reachable
  from hand-edited logs, an older producer, or a future ranker that widens the
  field.

  **Behavior change**: two facts about the old code govern the rest. A rank
  was only ever coerced or recorded on the entry naming `selected_tool`, so a
  malformed rank elsewhere never reached the coercion. And whether such a rank
  was counted at all came down to an equality check against the entry's
  position, which some non-integers passed (`true`, and any integral float).
  Grouped by what an operator observes:

  *A traceback becomes a report* (exit 1 via the existing `invalid` status,
  rather than a stack trace) — on the selected tool's entry, a
  `ranked_candidates[].rank` that is absent (`KeyError`), `null`
  (`TypeError`), a non-numeric string (`ValueError`), `0` (`ZeroDivisionError`
  in the MRR mean), or an oversized integer (`OverflowError`); and a
  non-hashable `candidate_tools` element (`TypeError`), when `candidate_count`
  matches the list length — a mismatch short-circuited the old condition
  before `set()`.

  *A previously clean report becomes `invalid`*, so the command now exits 1
  where it exited 0 — but only for inputs no other invariant already caught:
  a `rank` that is not an integer yet compares equal to the expected one
  (`true`, since `True == 1`, and `1.0`) on any entry, and a hashable
  non-string `candidate_tools` element such as `42`, which was accepted in
  silence.

  *An already-`invalid` report keeps its status and exit code while its
  numbers move.* A rejected entry naming `selected_tool` no longer contributes
  its rank, where before it was counted as a violation *and* recorded. That covers each condition the
  entry check tests — a rank not matching the entry's position (including one
  that used to be coerced, such as `"1"` or `1.5`), a non-string `tool`, a
  `tool` repeated within the list, and a `tool` absent from `candidate_tools`
  — and which numbers move depends on what else the record holds. If the
  selected tool's only entry is the rejected one, its rank is withheld:
  `selected_rank_known` and the `mrr` denominator drop, and the record reads
  as an alignment miss rather than a shrunken `at_k` denominator, so a
  `selected_tool` outside `candidate_tools` now scores as a miss. If a *later,
  duplicate* entry for the selected tool is the rejected one, the earlier
  valid rank stands instead of being overwritten, so the counters hold and the
  numbers improve — a duplicate at rank 3 behind a valid rank 1 moves `mrr`
  from `0.333333` to `1.0` and turns an `at_1` miss into a hit. When the rejected
  entry belongs to neither, only `invariant_violations` rises.

  *Unchanged*: a malformed rank on a non-selected entry that already counted;
  a non-hashable `candidate_tools` element behind a `candidate_count`
  mismatch; and the containers around the entries — a `ranked_candidates` that
  is not a list still contributes nothing and counts no violation, and a
  non-dict entry still counts one and stops the list.

  This does not close the whole class: the six numeric fields an admitted
  record can still overflow or serialize as `NaN` through
  (`relevance_score`, `risk_penalty`, `final_score`, `latency_ms`,
  `retry_count`, `cost`) are tracked separately in #856.

- **An untyped `--config` now honors `MEMTOMEM_STM_PROXY__CONFIG_PATH`**
  (#849, closes #848). Every `--config` option defaulted to the literal
  `~/.memtomem/stm_proxy.json`, so with the env var exported and no flag typed
  a command's file loads read the default file while its `STMConfig`-backed
  checks read the env-named one — `mms doctor` could validate the schema of
  one file while the checks built from `STMConfig` reported on the other, and
  `mms init`/`register`/`project route` wrote to a file the server never
  reads. All `--config`
  options now resolve explicit flag > env `CONFIG_PATH` > default, and
  doctor's `config file` check names which source picked the file.
  **Behavior change**: no-flag runs with the env var set now act on the
  env-named file (previously the default file); help text renders the default
  as `[default: (~/.memtomem/stm_proxy.json)]` (Click's dynamic-default
  form). Every env spelling the server honors steers the CLI the same way
  (case-equivalents and the bare `MEMTOMEM_STM_PROXY` JSON payload included);
  a present-but-empty value falls back to the default file — the server
  degrades on the directory it coerces to, and a CLI command needs a real
  file target.

- **An explicit `--config` now steers the checks that build an `STMConfig`**
  (#846, closes #839). The flag lived only in Click, so every bare
  `STMConfig()` behind a CLI check resolved from
  `MEMTOMEM_STM_PROXY__CONFIG_PATH` or the field default — and once #838 made
  that construction file-dependent, `mms doctor --config other.json` could
  report the `ltm server` check as a validation error about a subtree that
  check does not read, while `mms stats` silently used the default feedback
  database. The path is now injected into the construction, and the flag is
  honored whenever Click reports a non-default source for it (typed on the
  command line, or supplied through `default_map`); otherwise the environment
  keeps governing, as before. **Behavior change**: `mms doctor`, `mms health`,
  and `mms stats` run their `STMConfig`-backed checks against the file named
  by `--config`, where with `MEMTOMEM_STM_PROXY__CONFIG_PATH` set they
  previously ran against the env-named file, and the registration flow behind
  `mms init` and `mms register` resolves the host runtime policy it serializes
  into the registration's environment — the registered command itself is fixed
  independently — from that same file. `mms hook install` has
  no `--config` option and still resolves its policy from the ambient
  environment. This is the typed-flag half of the split; the untyped half is
  the `CONFIG_PATH` entry above.

- **A bare `MEMTOMEM_STM_PROXY` JSON payload is visible to the overlay**
  (#845, closes #840). pydantic-settings honors that variable as one payload
  for the whole proxy block, but the overlay's name filter required the
  trailing `__` — so the variable configured the running server while every
  overlay-based diagnostic (doctor's effective-config validation, `mms stats`,
  `mms tune`, hot reload) reasoned about a config the server was not running,
  and with a config file present the file appeared to win. The filter now
  accepts the exact bare name. A payload that is not an object, and one that
  is not valid JSON, are each ignored with a warning saying the server itself
  rejects that environment at startup; a `null` payload stays silent.
  **Behavior change**: `env > file` precedence now holds for the bare payload
  and hints can name it. Variables carrying the `__` delimiter resolve exactly
  as before. Two hint-attribution changes come with it: a hint no longer drops
  a deeper variable when a block-name object payload appears later in the
  environment, and it no longer names a descendant that settings ignores
  because a non-mapping parent shadows it, in either environment order.

- **Overriding one field of a file-declared upstream server no longer breaks
  every `STMConfig()`** (#838, closes #835).
  `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<NAME>__<FIELD>` is the documented
  `env > file > defaults` shape, but pydantic-settings validated the env-only
  fragment, where a server carrying a single overridden field has no
  `prefix` — so the override did not lose to the file, it stopped the config
  from constructing at all, naming a field the operator had set in a file the
  process never opened. It killed the server before logging was configured and
  degraded every CLI construction behind its guards. A completion source
  ordered below the environment now supplies the file's entry for exactly the
  server names the environment mentions, and the hint names the variable to
  edit — which, for a missing field, is never the field the validation error
  reports. Server names match without case folding in the per-field form,
  which `docs/configuration.md` and `docs/reference/environment-variables.md`
  now state. **Behavior change**: `STMConfig()` reads the config file when the
  environment overrides an upstream server's field, where it previously never
  opened it; only the mentioned server names are read out of it, the file's
  entry is emitted only when the completed server validates, and a server only
  the environment declares still fails to validate as before.

- **JSON-valued environment overrides are decoded the way the server decodes
  them** (#836, closes #834). The overlay stored every
  `MEMTOMEM_STM_PROXY__*` value as a raw string while the server's
  pydantic-settings JSON-decode complex fields, so every variable the
  documentation already types as JSON diverged — the aggregate
  `UPSTREAM_SERVERS` map, `TOOLGRAPH__ARGS`, `TOOLGRAPH__SERVER_NAME_MAP`,
  `CACHE`, and per-server `ARGS`/`ENV`/`HEADERS`. What an operator saw was
  `mms doctor` failing its `config schema` check against their valid file —
  `config file present but fails validation — a running server falls back to
  env/defaults` — with a next action pointing at `mms config validate`, which
  passes by contract because it is file-only; hot reload discarded the same
  config. Complex fields are now decoded and scalars
  are not, so a `command` of `"null"` stays a command; field-key casing inside
  a decoded payload is canonicalized, stopping at container boundaries, so
  `CACHE='{"ENABLED": false}'` configures the server; name matching is
  case-insensitive with case-equivalent names collapsing; and malformed JSON
  stays raw so validation names the field. **Behavior change**: on affected
  configs `mms doctor` now reports `PASS config schema` and exits 0 where it
  previously reported that failure and exited 1, and it probes env-declared
  upstream servers it used to ignore. Hints no longer invent variables nobody
  set, nor echo an operator's own mapping keys back into the warning.

- **`mms doctor` flags upstream servers configured behind a disabled proxy**
  (#833, closes #831). Upstream tools register only inside the
  `config.proxy.enabled` gate and that field defaults to `False`, so a
  hand-written `stm_proxy.json` omitting the top-level `"enabled": true`
  advertised zero upstream tools while doctor reported `PASS upstream: fx 1
  tool(s)` and exited 0. A new `proxy enabled` check reports the unset case as
  `proxy disabled — "enabled" is unset (defaults to false); <N> configured
  upstream server(s) will NOT be advertised to MCP clients`, and an explicit
  `false` as control-only mode. The same predicate now drives a single runtime
  warning and an advisory in `mms config validate`, and doctor's server-shaped
  checks all read the same env-overlaid map. **Behavior change**: a config
  with `upstream_servers` and no top-level `enabled` key makes `mms doctor`
  exit 1 where it previously exited 0, which can newly fail a scripted
  quickstart gate; the fix is the printed next action, or pinning `"enabled":
  false` to declare control-only mode, which downgrades the check to a
  warning. `mms config validate` gains the advisory but never changes its exit
  code.

- **`"compression": "progressive"` applies its defaults when the sibling
  block is omitted** (#832, closes #830). The gate required both the strategy
  and a `progressive` block, and the progressive compressor is a no-op on the
  generic path, so such a server shipped the full upstream response verbatim —
  no chunking, no footer, and no warning, with the ratio guard unable to catch
  a 1.0 no-op ratio. The block now defaults to `ProgressiveConfig()` when the
  resolved strategy is progressive, applied after the tool-override merge so
  that non-progressive servers keep their response-cache fingerprint.
  `docs/compression.md` states that the block is optional and lists the
  defaults it applies (`chunk_size` 4000, `max_stored` 200, `ttl_seconds`
  1800, `include_structure_hint` true). **Behavior change**: on such servers a
  response longer than `chunk_size` now returns a first chunk plus the
  `stm_proxy_read_more` footer instead of the whole body — responses that
  already fit are still returned unchanged — and those servers take a one-time
  response-cache invalidation as the fingerprint flips from null to the
  defaults, re-fetching bodies that were cached as the uncompressed
  passthroughs this bug produced.

- **`mms add --from-clients` no longer saves a prefix longer than the
  tool-name hard limit once a truncated base collides 99 times** (#826,
  closes #825). Truncation reserved a fixed two characters for the collision
  suffix, which covers `2` through `99`; the hundredth server sharing a
  truncated base took a three-digit suffix and overflowed by one character,
  leaving zero room for the upstream tool name so clients drop those tools
  silently. The two-char reservation stays — it is what every sub-100 case
  resolves on — and the base now gives up one further character at a time
  for as long as the suffixed value still overflows. **Behavior change**:
  past 99 collisions on one truncated base the saved prefix is shorter than
  before, where the old value was one the tool-name budget forbids; every
  prefix below that threshold is byte-for-byte unchanged. The one case still
  without an answer is a `prefix_hard_limit()` near zero — reachable only by
  pointing `MMS_CLIENT_SERVER_NAME` at an absurdly long client-side name —
  where no suffix fits at all; that was equally true before.

## [0.2.0] — 2026-08-10

### Upgrade notes

- **If memtomem-stm shares a Python environment with memtomem core, upgrade
  core to 0.4.0 with it.** The proxy now requires `mcp[cli]>=2,<3`, and 0.4.0
  is the first core release on that SDK major: core 0.3.14 caps `mcp<2`, so a
  resolver refuses the pair outright, while 0.3.13 and earlier declare no upper
  bound and instead fail at import once `mcp` 2.x is installed
  (`mcp.server.fastmcp` is gone). Installing memtomem-stm 0.1.45 alongside core
  0.3.x is the fallback if you cannot move both. **Separate environments are
  unaffected** — including the documented one-`uv tool install`-per-package
  setup — because the two are separate processes that talk over MCP, not
  Python imports. The weekly compatibility matrix exercises exactly that: this
  proxy on `mcp` 2.x against cores 0.3.8 through 0.3.14 pinned to `mcp<2`
  (#801).
- **`mms doctor` now exits 1 on an unreachable Ollama endpoint or a missing
  model** that the effective config actively depends on, where it previously
  passed while runtime silently fell back to BM25 or truncation. Dormant LLM
  blocks, `auto`, extraction, and non-Ollama providers are still not probed
  (#820).
- **`mms add --from-clients` suggests different prefixes in two cases**:
  underscore runs now collapse with `_{2,}` (`a___b` → `a_b`, where the old
  single pass left `a__b` — a value the proxy refuses to load), and an
  over-budget suggestion is truncated to the tool-name hard limit instead of
  being offered to a prompt (#819).

### Added

- **`mms doctor` now diagnoses active Ollama model dependencies** (#820,
  closes #818).
  The env-overlaid effective config is inspected for embedding relevance and
  explicit `llm_summary` compression, shared base URLs receive one passive
  `/api/tags` inventory request, and missing models get an `ollama pull` next
  action on the default local endpoint (any other endpoint gets a verify hint
  naming the endpoint and models, since plain `ollama` commands act only on
  the default instance). Dormant LLM blocks, `auto`, extraction (unwired in the bundled
  server), and non-Ollama providers are not probed. Live-Ollama CI remains out
  of scope; coverage uses mocked inventories and a dead port. **Behavior
  change**: a configured Ollama endpoint that is unreachable or lacks its
  configured model now makes `mms doctor` exit 1 instead of silently passing
  while runtime falls back to BM25 or truncation.
- **`mms add --from-clients` gained a non-interactive selection path: `--all`
  and `--select NAME[,NAME...]`** (#819, closes #817). The bulk-import flow was
  interactive-only — a numbered selection prompt plus a per-server prefix
  prompt — so scripts had to drive it through stdin, where a stray line
  silently becomes the *prefix*. Either flag replaces both prompts and makes
  the run non-interactive even on a TTY, including the `--prune` confirmation
  (there `--prune` becomes the only way to consent). `--json` is now accepted
  with a selection flag and emits one document listing the imported and
  skipped servers with `env`/`headers` redacted; without one it remains a
  usage error. `--select` distinguishes its two failure modes: a name no MCP
  client advertises exits 1 (`unknown_server`) before anything is written,
  while a name already registered here is skipped with a warning and exit 0,
  so re-running the same import stays idempotent. Prefixes come from the
  existing suggestion rule (name sanitized, numeric suffix on collision).
  **Behavior change**: suggested prefixes now collapse underscore runs with
  `_{2,}` instead of a single `replace("__", "_")` pass, which left `__`
  behind on odd-length runs (`a___b` → `a__b`) — a value the proxy refuses to
  load; and an over-budget suggestion is truncated to the tool-name hard limit
  rather than offered to a prompt.

### Changed

- **Migrated to the `mcp` 2.0 SDK; the requirement is now `mcp[cli]>=2,<3`**
  (#801). 0.1.45 capped below 2.0 because the SDK removed both
  `streamablehttp_client` and `mcp.server.fastmcp`. The proxy now builds on
  `mcp.server.mcpserver.MCPServer` and `streamable_http_client`, and declares
  `httpx2` directly — 2.0 moved its HTTP client there, and streamable-HTTP
  upstream headers/timeouts now ride an injected `httpx2.AsyncClient` instead
  of `timeout=`/`sse_read_timeout=` keyword arguments (same budgets: the
  connect timeout covers connect/write/pool, the read leg keeps the SDK's
  long default so live streams are not cut short).
  **Behavior change**: the floor is hard — the SDK supports no dual 1.x/2.x
  codebase — so **a Python environment holding both memtomem-stm and memtomem
  core needs core 0.4.0**; a resolver will refuse a mix of one package on
  `mcp` 1.x and one on 2.x. This is a packaging constraint, not a protocol
  one: separate environments keep working against older cores, which is what
  the core-compatibility matrix asserts. The proxy's own wire behavior is
  unchanged.
- **Fixed a silent drop of `tools/list_changed` under the 2.0 SDK.** 2.0 turned
  `ServerNotification` from a RootModel into a plain union, so the notification
  handler receives the notification itself and the previous `.root` unwrap
  would have matched nothing — leaving the cache-eligibility gate replaying a
  stale read-only verdict after an upstream re-declared a tool (#557's
  failure mode). The handler now matches the notification directly.

## [0.1.45] — 2026-08-01

Emergency patch: a fresh, unconstrained install of 0.1.44 or earlier from
PyPI fails at import once `mcp` 2.0.0 is the newest release. The dependency
declared no upper bound, so resolution picked up an SDK that had removed both
`streamablehttp_client` and `mcp.server.fastmcp`. Installs that pinned `mcp`
themselves — including the `uvx` command in the reviewed-resume guide, which
already carries `mcp<2` — are unaffected, as is any environment already
resolved against 1.x. Upgrade if your install is broken; nothing else in this
release changes observable behavior.

### Security

- docs: `SECURITY.md` corrects two published claims that were broader than the
  code. "No SSRF concerns" is replaced by an explicit statement that STM ships
  no arbitrary end-user URL-fetch tool but that operator-configured outbound
  endpoints — SSE/streamable-HTTP upstreams, network LTM, hosted compression or
  relevance providers, Langfuse, OTLP — remain in scope for egress and
  SSRF-style network-boundary review. Secret auto-detection is documented as
  excluding matches from the response cache; the additional claim that it also
  excludes them from LTM indexing only holds for the library-mode
  `ProxyManager(index_engine=...)` extension, since the bundled `mms` server
  does not index tool responses at all. **Behavior change**: none external —
  the code is unchanged, the previously documented guarantees were overstated.
  (#800)

### Changed

- docs: refresh the public documentation for Core 0.3.13 and rebuild the drift
  checks that guard it. The environment reference is now a complete `STMConfig`
  inventory compared against the model itself, `docs/compression.md` states what
  `consumer_model` actually does (one-directional ceilings, not strategy
  selection), and the reviewed-resume guide gains a cleanup section whose
  Core-side commands (`mm review reject`, `mm pinned delete`,
  `mm gc orphan-sources`) the released-Core advisory now executes rather than
  substring-matches. **Behavior change**: none external — `mms init --help` and
  `mms hook --help` render corrected text for options that already existed.
  (#800)
- tests: the public-docs link checker is rebuilt on `markdown-it-py` (new
  **dev-group** dependency; the shipped wheel gains nothing) and now refuses two
  GFM constructs a CommonMark parser reads differently — footnote definitions,
  and an unescaped `|` inside a table-cell link text. Contributors writing
  either will see `tests/test_docs_links.py` fail with the reason. (#800)

### Fixed

- docs: `mms hook --host auto` does resolve Codex from a non-empty `turn_id`;
  the docstring and CLI help claimed it could not. (#800)
- docs: `MEMTOMEM_STM_PROXY__EXTRACTION__LLM__*` are documented for the first
  time, with the caveat that the block is absent by default and the extractor
  then uses a different profile (`ollama` / `qwen3:4b` / 1000 tokens) than the
  field defaults the table lists. (#800)
- docs: the reviewed-resume guide repeats its `mcp<2` constraint on the `uvx`
  command STM uses to launch the LTM server. `uvx` resolves its own
  environment, so pinning only the `uv tool install` left the actual Core
  process free to resolve `mcp` 2.x. (#800)
- deps: STM's own `mcp[cli]` requirement is capped at `<2`, so a fresh install
  from the index no longer resolves `mcp` 2.x. 2.0 removed both
  `streamablehttp_client` and `mcp.server.fastmcp`, which the proxy imports at
  module scope — every install of 0.1.44 and earlier made after 2.0 shipped
  failed at import. `uv.lock` pinned 1.x, so CI and checkout-based development
  never resolved 2.0 and the break was visible only on the install-from-index
  path. The cap is a stopgap; #801 tracks the migration that lifts it. (#802)

## [0.1.44] — 2026-07-30

### Upgrade notes

- **Behavior change**: STM can now export its own spans over OTLP/HTTP to an
  OpenTelemetry collector (`MEMTOMEM_STM_OTLP__ENABLED=1`). This is a new
  **outbound network path** and is off by default; enabling it requires the
  new `otlp` extra. Exported attributes are body-free by construction — no
  response content, no error messages, no tool arguments. See
  [OTLP Span Export](docs/otlp-export.md). (#791, #792)
- **Behavior change**: root STM startup-configuration validation errors no
  longer render pydantic's `input_value`. A block that failed to coerce as a
  whole previously echoed it verbatim in the error the server logs and
  surfaces to MCP clients, which could include `otlp.headers` or
  `langfuse.secret_key`. Two limits worth knowing: it covers errors raised
  through `STMConfig` (validating a sub-model directly still renders
  `input_value`), and it covers that field only — a validator that
  deliberately interpolates a value into its own message (e.g. `daemon.host`)
  still shows it. (#792)
- **Behavior change**: Toolgraph identity-bearing request and verdict fields
  that contain a lone surrogate are now refused as protocol errors under
  `on_protocol_error`; they are never non-injectively escaped. That knob
  defaults to `fail_start`, so an `eligible_tools` payload carrying one
  refuses server startup rather than degrading — and the response check is
  deliberately whole-payload, covering identity fields STM does not itself
  read (`eligible`, `tool_key`). Set the knob to `open` or `closed` if you
  would rather degrade than block on a provider you do not control. Request
  validation runs before the consult cache branch, so cold and warm starts have
  the same enforcement posture; because a cached row stores only the verdict's
  raw facts, response-field identities cannot be revalidated from it, so rows
  written before this policy are dropped and one full consult re-runs after
  upgrade. Stored SQLite identifiers in compression feedback, metrics,
  progressive-read telemetry, and surfacing feedback are likewise refused
  rather than rewritten. (#788, fixes #783)
- The response cache is upgraded to schema v5 and performs a one-time cache
  reset on first run after upgrade: the key derivation is now framed, so every
  stored key changes and the pre-upgrade rows are unreachable. No
  configuration or API change; entries repopulate on use. (#795, fixes #784)
- **Behavior change**: `mms stats --tool` now refuses a filter that is not
  valid UTF-8 as a usage error (exit 2) instead of reporting an all-time zero
  (`--json`) or dying with `UnicodeEncodeError` on the filter echo (human
  form). (#788, fixes #783)

### Added

- docs: record the ecosystem integration decision as ADR 0001 — per-boundary
  contracts with named deferral gates (tracegraph, agent-guard, vigil,
  syncmill) instead of a generic adapter, plus a `docs/adr/` index and drift
  pins for the paths and claims the ADR makes. Stage ordering/status lives in
  the tracking issue (#789). (#790)
- observability: opt-in OTLP/HTTP span export, satisfying ADR 0001's
  `otlp-telemetry-export` gate. Spans carry real W3C trace/span ids and real
  in-process parentage — `proxy_call` with the pipeline stages and a new
  `upstream_rpc` span nested under it — rather than anything reconstructed
  from the selection log. Attributes are admitted per span and only when STM
  itself derived the value, so response content, error messages, tool
  arguments and configured header values never become telemetry. (Headers are
  still sent as HTTP headers on the export request — that is what
  authenticates STM to the collector.)
  Enable with the `otlp` extra and `MEMTOMEM_STM_OTLP__*`; counters surface
  in `stm_proxy_health`. (#791, #792)

### Fixed

- proxy: derive the tool-graph consult cache's scope key from framed
  components, closing the same collision #784 fixed in the response cache. The
  old derivation joined five components on a bare NUL, and `agent_id` /
  `query_profile` are free-form and adjacent — nothing on the path rejects a
  NUL in either, since `validate_toolgraph_identifier` refuses lone surrogates
  only — so two distinct scopes could share one row and a consult's cached
  facts could decide policy for a different scope. The framing primitive is now
  shared by both caches (`utils/digest.framed_digest`) rather than written
  twice; the response cache's derivation is byte-identical and its rows are not
  affected. The consult cache gains a private `toolgraph_meta` table stamping
  its scope-key version, so the rows orphaned by this change are purged once on
  first start instead of occupying scope slots until `_trim` ages them out —
  deliberately not `PRAGMA user_version`, which belongs to the database rather
  than the table and so would skip the purge whenever `consult_cache_path`
  points at a file another component already stamped. (#797, fixes #794)

- cli: display-escape the remaining raw terminal renders in `mms host`, `mms
  project` and the shared write lock — the timestamp fields `last_imported`
  and `last_seen`, the registry/sidecar paths in the five `mms host sync
  --apply` summary lines, the `mms project list --prune` lock-timeout and
  `mms project route` config-error messages, and all four write-lock
  boundaries. The timestamps are typed as bare `str`, so a hand-edited or
  imported TOML can put a CR or ESC in one (a lone surrogate it cannot — TOML
  refuses a non-scalar escape); the paths are `HOME`-derived, where an
  undecodable byte becomes a lone surrogate and the render raises *after* the
  write has already landed. `--json` output is unchanged: the escape is at the
  human render, and the config-lock JSON envelope still carries the logical
  raw message. (#796, fixes #786)

- proxy: derive the response-cache key from framed components so it is
  injective over the serialized
  `(server, tool, args, context_query, config_fingerprint)` — `args` by its
  JSON rendering, which is what the upstream tool receives, so trees that
  render identically keep sharing one row on purpose.
  The old derivation joined the components on a bare NUL and serialized two of
  them with `ensure_ascii=True`, so two distinct calls could hash to the same
  key and one call's cached body was served for the other: a NUL inside an
  upstream server or tool name shifted the component boundary (nothing on the
  path rejects one), and an astral scalar in the arguments rendered as the
  same escaped text as two lone surrogate code units. Each component is now
  length-prefixed and serialized with `ensure_ascii=False`, behind a
  `_KEY_SCHEMA_VERSION` bump to v5. (#795, fixes #784)

- observability: refuse an OTLP endpoint whose path trips the credential
  screen, and narrow the SDK log screen. The HTTP transport logs its request
  line on every *successful* export, so a token in the endpoint path was
  written out in full by a logger STM does not own — refusing the endpoint is
  the boundary STM controls, and `urllib3`/`requests` are deliberately left
  unfiltered since the whole process shares them. The screen on the two
  OpenTelemetry loggers now inspects every formatter-visible channel
  (`exc_info`, `stack_info`, `extra=`, not just the message), drops rather
  than rewrites a record that trips it, fails closed on a record it cannot
  render, and is detached at shutdown. (#793)

- config: keep a configured credential out of the startup validation error the
  server logs and surfaces to MCP clients. A child model's
  `hide_input_in_errors` does not govern an error raised on the *parent* field,
  so a block that failed to coerce as a whole — `otlp` carrying its `headers`,
  `langfuse` carrying its `secret_key` — rendered verbatim as pydantic's
  `input_value`. The setting is now on `STMConfig` itself, which is the path
  every startup validation takes; `OtlpExportConfig` sets it too, so validating
  that one model directly is covered as well. The other sub-models are not, and
  a validator that interpolates a value into its own message (e.g.
  `DaemonConfig.host`) still shows it either way. (#792)

- Lone surrogates in SQLite-bound diagnostic/content fields and nested
  extraction JSON are escaped once at ingest, while legacy surfacing memory-ID
  JSON omits unencodable identifiers on display/stat reads without aliasing
  them to an existing literal `\udxxx` ID. Query-only digest inputs in
  surfacing cache keys, persisted query hashes, and tool-relevance telemetry
  now hash with `surrogatepass`, preserving clean digest values and keeping a
  raw surrogate distinct from its six-character literal twin. Observability
  stats filters and surfacing-feedback identifiers are rejected at their
  response boundary with sanitized, UTF-8-safe errors. (#788, fixes #783)
- Negative-feedback counts now drop only the unencodable memory IDs instead of
  the whole batch, so one bad ID no longer suppresses surfacing demotion for
  the valid IDs beside it. A refused stats filter also keeps reporting the
  schema-capability flags (`schema_outdated`,
  `diagnostics_recovery_supported`) accurately: they describe the file, not the
  filter. (#788, fixes #783)
- Core memory IDs are no longer aliased at ingest. `_core_json_loads` scrubbed
  the whole parsed payload, so a chunk ID core sent as a real lone surrogate
  and one sent as the six literal characters `\ud800` arrived as the same
  value — and the new identifier refusal, running after that rewrite, accepted
  it. Content is still escaped at ingest, but `id` / `chunk_id` / `block_id`
  now arrive unmodified and the search and context-compose parsers drop an item
  whose ID they cannot encode. (#788, fixes #783)

## [0.1.43] — 2026-07-26

### Upgrade notes

- The `# copy/paste hint unavailable: …` diagnostic now reads `a value contains
  characters that cannot be displayed safely` rather than `a value contains
  line-break or NUL characters`, and stands in for a command whose values carry
  any terminal-hostile character, not only CR/LF/NUL. (#756)
- The JSON snippet printed by `mms register --mcp skip` now renders a
  terminal-hostile character in the interpolated `command` escaped, so the
  snippet is copy-pasteable where it previously carried the raw value. The
  server key beside it is the constant `memtomem-stm` and never carried one.
  `command` now goes through `json.dumps`, which is `ensure_ascii=True`, so
  **every** non-ASCII character in it — CJK, emoji, accented paths — renders as
  a `\uXXXX` escape where 0.1.42 emitted it literally. The snippet still parses
  to the same string. (#759)
- A multi-line message from a host client's CLI now renders as one escaped line
  in `mms eject`'s and `mms prune`'s failure lists, where it previously wrapped
  across several. (#759)
- `mms add <name>` now exits 1 with an `invalid_name` error — under `--json`
  too — for a name that is not valid UTF-8, where 0.1.42 aborted with an
  `UnicodeEncodeError` traceback having written nothing. The refusal is about
  encodability, not display: it covers a lone surrogate, not every
  terminal-hostile character. The same refusal applies to the other commands
  that create an upstream server. (#758)
- Across `mms import`, `mms host`, `mms project`, `mms config validate` and
  `mms hook`, a displayed value carrying a terminal-hostile character now
  renders escaped rather than raw, and the aligned tables pad by the displayed
  width. Values with nothing to escape render byte-identically, except
  `mms project disable`'s no-op line, which now lists MCP names as
  `none of a, b` instead of the Python list repr `none of ['a', 'b']`.
  Coverage is the sites listed in the entry below, not these commands
  wholesale; the rest is closed further down this section by #785, which
  extends the same escaping to the re-stamp diff's `command` and env keys,
  `mms project show`'s no-marker branches, and `mms hook`'s preview and errors.
  (#769, #770, #771, #772, #785)
- Proxied content is now modified in one case: a lone surrogate in an upstream
  response is delivered as its escaped `\udxxx` literal rather than failing the
  response that carries it. Clean responses are byte-identical. (#773)
- `stm_memory_propose`'s `max_content_chars` and the 512/256 limits on
  `source_ref` and `idempotency_key` now measure the *escaped* form, so a value
  packed with lone surrogates can be refused where its raw length fit, under
  that field's own reason — `content_too_large`, `source_ref_too_large` or
  `idempotency_key_too_large`. Payloads with no surrogate are unaffected. (#778)

### Fixed

- Terminal-hostile characters in a config-derived server name, source label or
  path no longer reach the terminal verbatim in a hint. The set covers what
  cannot be rendered or can rewrite the rendered line — control characters
  such as ESC, the line separators, and the bidirectional controls, among
  others. Its single authoritative definition is the `_disp_escapes`
  predicate — moved to `cli/_display.py` by #768 later in this release, and
  re-exported from `cli/proxy.py` — whose docstring enumerates the members and
  the reason each is in; read that rather than this sentence for the exact
  membership. Preserved: everything else, so CJK, emoji, ZWJ sequences and
  the plain LRM/RLM marks render as before, and a value with nothing to
  escape renders byte-identically. Config is plain
  `json.loads` with no character validation on server names, so an imported or
  hand-edited config could carry any of these.
  Prose escapes such a character in place, as `\uXXXX`. A runnable command
  cannot — an escaped token would paste as a *different* server name — so it is
  refused wholesale instead, extending the existing CR/LF/NUL guard to the same
  class. Both halves of a hint therefore now agree about the same character.
  Previously both printed such a name raw — for anything outside CR/LF/NUL
  neither half guarded it — and escaping the prose alone would have replaced
  that with a worse state: an escaped name in the `Note:` sentence and the
  raw one, live ESC and all, in the `mms eject` command on the line below.
  The **prose sites** covered are: `mms remove`'s eject `Note:` sentence, in
  both the server name and the imported-from label (an unrecognized
  `origin.source.kind` is displayed as recorded); the
  `# Remove '<name>' from <source>.` line, in both values; the
  `# Edit … and remove '<name>' under mcpServers.` line; the
  `# Edit <path> … <name>: <payload>` restore line, in the path, the name and
  the payload JSON, since of the set's members `json.dumps(…,
  ensure_ascii=False)` escapes only the C0 ones and so left the rest raw
  inside string values; and the `mms remove` flow's own
  server-not-found error, confirmation prompt and success line, which print the
  same key in the same screenful. The prompt is the one site where this was
  more than cosmetic — a CR in the name overwrote the rendered `[y/N]` the user
  was answering.
  In that same `# Edit` line the server name is now rendered by `json.dumps`
  rather than wrapped in literal quotes, so the fragment parses back to the
  exact key. A name containing `"` used to produce invalid JSON, and one
  containing `\` used to break it either way: followed by a character JSON
  does not define as an escape (`back\slash`) the fragment was outright
  invalid, while followed by one it does define (`back\bslash`) it parsed
  silently into a *different* key — a real backspace.
  **Behavior change**: the `# copy/paste hint unavailable: …` diagnostic now
  reads `a value contains characters that cannot be displayed safely` rather
  than `a value contains line-break or NUL characters`, and stands in for a
  command whose values carry any character in the class above, not only
  CR/LF/NUL. The wording names no Unicode category on purpose: the class spans
  several, so `control characters` would be false for the separators and the
  lone surrogates.
  `mms remove --json` embeds the eject hint in its `warnings` array, so for a
  name carrying one of these characters that string now contains `\uXXXX`
  escapes or the diagnostic; the array's shape is unchanged, and a name with
  nothing to escape produces a byte-identical string. Machine-readable fields
  (the `name` key in the result and in `--json` failures) stay raw. Those are
  data, not display: of the set's members `json.dumps` escapes the C0 ones,
  and the rest of the
  set round-trips through a JSON parser unharmed even though it is emitted
  literally. The exception is a lone surrogate, which `json.dumps` also emits
  literally but which then cannot be encoded at all — see the residuals below.
  This closes the display wart the #752 entry below documents as out of scope
  for #751. Residuals: a backslash is never escaped by the display sanitizer,
  which keeps Windows paths readable and leaves any backslash escape
  `json.dumps` already produced intact, but makes the encoding non-injective
  (a name containing the literal text
  `\u001B` renders like one containing a real ESC). Within the `# Edit` line
  the escapes are mixed-case: a character `json.dumps` already escapes itself
  keeps its lowercase form, while one it leaves raw under `ensure_ascii=False`
  — every member of the set outside C0 — is then escaped uppercase by the
  sanitizer, as the path always is. A lone
  surrogate in a `--json` payload is a different matter: `json.dumps` returns
  it unescaped and writing that document to the terminal then raises, so the
  command emits no JSON at all. That predates this change and is unaffected by
  it; see #757. And the
  remaining prose sites the sweep found — the `mms list` and `mms prune`
  tables, the discovery/`mms add` flow, the eject summary and backup-log lines,
  and `mms health --names` / `mms doctor` — are deferred to #755.
  (#756, fixes #754)
- The same display escaping now covers the rest of the terminal output that
  carries a value nobody validated. Which values those are, by command:
  `mms list`'s table cells (name, prefix, transport, compression, origin,
  command/URL); `mms prune`'s and the import previews' candidate rows, whose
  command/URL cell comes from *another* client's config; the discovery flow's
  `Configuring '<name>'` header, probe results and import summary; `mms add`'s
  own name echoes and its `--validate` failure text; `mms eject`'s refusal
  reason, plan, warning, secret-gate prompt and failure lines; `mms health`'s
  server lines and, under `--names`, the tool names the upstream advertised
  over `tools/list`; `mms doctor`'s check labels and details; `mms stats`'s
  per-tool compression table and `mms tune`'s preview, selector and per-tool
  confirmation prompt, which key on tool names recorded from the upstream at
  call time; `mms surfacing`'s name echoes; `mms gateway status`/`explain`;
  the prefix-collision error; and the config-validation warning shared by
  `status`, `health` and `tune`, whose text names the offending config key.
  Unchanged: every `--json`
  payload and every `_json_fail` envelope keep raw values — those are decoded
  by a consumer, not read off a terminal — as do the copy/paste hints, which
  `_shell_join` already refuses wholesale for this character class. Also
  untouched, and not part of this change: values passed as argv by the user
  running the command, and the same class of site in `mms host`,
  `mms project`, `mms import`, `mms config validate` and `mms hook`, whose
  modules have no access to this helper.
  Three of these were more than cosmetic. `mms health --names` and the two
  metrics-derived tables are the first sites where the value is chosen by a
  *remote* party rather than by whoever wrote the config: a proxied server
  picks the tool names it advertises, so reaching this output needed no
  access to any file on the machine — and in `mms tune` such a name renders
  inside the prompt whose answer authorizes a config write. And in
  `mms list`, a name containing a lone surrogate — `"\ud800"` is a legal JSON
  escape, so such a config loads fine — made the command exit 1 with a bare
  `UnicodeEncodeError` and print no table at all; the row now renders with the
  character escaped. (The `--json` half of that failure is #757, separate.)
  Column widths are unchanged: an escaped value is longer than its raw form
  and so overflows its cell, exactly as an over-long ordinary name already
  did. `mms prune`'s preview, the one table whose width is computed rather
  than fixed, measures the escaped names so its second column stays aligned.
  Names are still padded by character count, so a CJK or emoji name misaligns
  the table by as much as it did before — that is unrelated and untouched.
  **Behavior change**: the JSON snippet printed by `mms register --mcp skip`
  and by `mms init`'s skip option now renders `command` through `json.dumps`
  like the neighbouring `args` and `env`, instead of wrapping the value in
  literal quotes. The snippet is meant to be pasted into a client's config
  file, and for any path containing `\` or `"` — on Windows, every path — it
  previously produced a document that would not parse back. A path needing no
  escaping renders byte-identically.
  **Behavior change**: a multi-line message from a host client's CLI now
  renders as one escaped line in `mms eject`'s and `mms prune`'s failure
  lists, where it previously wrapped across several.
  (#759, fixes #755)
- The same display escaping now reaches the CLI surfaces the earlier sweeps
  left, closing the sites #760 enumerates plus several they do not name. By
  command: `mms import`'s plan listing (candidate name, source label, command,
  the conflict line's `reason`, and the env summary — escaped inside
  `_format_env_summary`, so `mms host sync` is covered by the same change, and
  after redaction on the default path — `--show-imported` remains an explicit
  opt-in that displays real values, escaped but not redacted);
  `mms host`'s `status` and `scan` tables, every `sync --plan` bucket, the
  re-stamp diff's name and `Source:` lines, and the `--apply` confirmation
  prompt; `mms project`'s six echo sites, its marker-backed `show` output, its
  tab-separated `list`, and eleven error messages;
  and `mms config validate` and `mms hook`, covering each error, unknown key and
  warning, the hook change path and the backup path on both apply branches.
  Column-aligned surfaces pad by the *displayed* width, so an escaped value no
  longer offsets the columns after it.
  Two of these are more than cosmetic. The `mms host sync --apply` prompt
  authorizes removing registry entries, and a CR in a name overwrites the
  rendered `[y/N]` the user is answering. And `mms project enable` / `show NAME`
  echo a name straight from argv, where POSIX `surrogateescape` decoding
  produces a lone surrogate with nothing hostile on disk at all — so the *error*
  prose is the first place such a value renders.
  Values this package writes itself stay raw, as do the `--json` legs, which are
  pinned by tests.
  Not covered by this sweep, and closed further down this section: the
  re-stamp diff's `command` and env-key fields, the two `mms project show`
  fallback branches, and `mms hook`'s preview and error messages.
  **Behavior change**: on these surfaces a value carrying a terminal-hostile
  character now renders as its `\uXXXX` escape rather than raw, and the
  aligned tables pad by that displayed width. A value with nothing to escape
  renders byte-identically, with one exception: `mms project disable`'s no-op
  line now lists the MCP names as `none of a, b` rather than the Python list
  repr `none of ['a', 'b']`. (#769, #770, #771, #772, issue #760)
- A lone surrogate in a config no longer crashes the CLI's JSON output after
  the write it was reporting. `json.dumps(..., ensure_ascii=False)` — which
  keeps CJK and emoji readable — leaves such a code unit raw in the string it
  returns, so the `UnicodeEncodeError` landed at the `click.echo` or file write
  that encoded it. `mms remove <name> --yes --json` deleted the entry, saved
  the config, and *then* failed rendering the report: exit 1 and empty stdout
  for an operation that had succeeded. Every JSON document the CLI emits — the
  `--json` legs of `add`/`remove`/`prune`/`eject` including their error and
  `confirmation_required` envelopes, the read-only `status`/`list`/`stats`/
  `health`/`doctor`/`tune` payloads, `mms host`, `mms project route`,
  `mms config validate`, the lock-timeout envelope, and the PostToolUse hook's
  reply to Claude/Codex/Cursor — and every JSON config writer that passed
  `ensure_ascii=False` now goes through a serializer that re-escapes those code
  units as `\udxxx`. (The writers that omit it, and the TOML writers, were never
  exposed.) Two things
  could supply one: config is plain `json.loads` with no character validation
  and `"\ud800"` is a legal JSON escape, so an imported or hand-edited config
  could carry it as a server name; and on POSIX a command-line argument holding
  a byte that is not valid UTF-8 is decoded with `surrogateescape`, so
  `mms add $'s\xffv' ...` alone produced a name the CLI then could not write.
  Clean payloads render byte-identically, and a rewritten config decodes back to
  the identical name rather than losing the entry. `mms eject`'s manual
  `claude mcp add-json` hint is not a JSON document and needs none of this: its
  command form is refused wholesale by `_shell_join` and its `# Edit` form is
  display-escaped, both since #756. The argv `mms eject` actually spawns was
  the real remaining exposure there — see the entry below. (#758, fixes #757)
- The commands that *create* an upstream server now refuse a name that is not
  valid UTF-8, rather than storing one that fails later. Being writable is not
  the same as being usable: the server name is the first component of the
  response-cache key and part of the Toolgraph contract fingerprint, both of
  which hash encoded bytes and raise on such a character, and TOML cannot
  represent it at all, so `mms import`'s registry could never hold one either.
  **Behavior change**: `mms add <name>` now exits 1 with an `invalid_name`
  error — under `--json` too — where it previously aborted with an
  `UnicodeEncodeError` traceback having written nothing. `mms init`'s manual
  prompt refuses as well (its `--json` envelope reports the generic setup
  failure, not `invalid_name`), and the discovery scan behind
  `mms add --from-clients` and `mms init` skips such an entry, with a note on
  stderr, instead of importing it — so the other servers in that host config
  still import. `list`, `remove`, `surfacing` and the rest stay permissive by
  design, so a config that already holds such a name can be inspected and
  repaired: `mms remove` clears the entry and `mms surfacing <name> off`
  toggles it in either output mode, this change covering the `--json` reports
  and the display escape covering the printed lines. Making the config writable
  is what newly exposed that second half — before it, these commands failed
  inside the write, so nothing had changed yet; afterwards the write lands and
  only the report can still fail. Every command that writes the config was
  re-checked by running it against such a config and comparing the file before
  and after, and none now mutates and then raises. The read-only renderings of
  `mms list`, `mms doctor` and `mms health` print the name display-escaped
  rather than raising, as of #759 — the two escapes meet there, and a test
  pins all three text legs so a regression in either shows up as a crash.
  `mms eject` is checked the same way before it spawns either `claude mcp`
  verb: the name and payload go out as subprocess arguments, which encode to
  UTF-8, so the command now reports "server name or payload is not valid
  UTF-8" and leaves both sides intact where it previously raised — after the
  destructive pre-remove, on the `--force` path. (#758)
- The daemon starts, and every daemon-touching CLI command runs, when
  `MEMTOMEM_STM_HOOK_SURFACE_TOOLS` holds a byte that is not valid UTF-8. That
  variable is folded verbatim into the daemon's config fingerprint, which is
  hashed by encoding it — and on POSIX an environment variable carrying such a
  byte is decoded with `surrogateescape`, so a lone surrogate reached that
  encode with no config file involved. The fingerprint is frozen in
  `DaemonServer.__init__`, before `serve()` and outside any `try`, so the
  resulting `UnicodeEncodeError` meant the daemon process never started;
  `mms daemon start`, and `mms daemon status`/`stop` through the client's
  `_live_handshake_candidate`, exited on an uncaught traceback. The fingerprint
  now escapes lone surrogates before hashing, the same treatment `--json`
  payloads have had since #758. It stays a fingerprint: distinct env values
  still produce distinct digests, so two configs cannot collapse onto one
  handshake or lock file. A value with nothing to escape hashes byte-identically
  to before, so no existing daemon is orphaned by this. (#765, issue #761)
- A lone surrogate in a hook↔daemon frame no longer fails the connection.
  `encode_line` ends in an explicit `.encode("utf-8")`, so such a frame raised
  and the peer saw the socket close with no response — a hook waiting on a
  reply, not an error it could report. Both ends are now covered, not just the
  write end: the frame is serialized through the same surrogate-escaping writer
  the `--json` legs use, and `read_message` escapes what it decodes. The read
  half is load-bearing rather than belt-and-braces, because the write half's
  escape is the *JSON* one and `json.loads` decodes it faithfully back into the
  code unit — escaping only on the way out would have moved the failure into
  the receiving process, at whichever encode it reached next. It also covers a
  peer that never escaped it. A frame with nothing to escape is byte-identical
  on the wire and decodes to an equal object, so this is invisible to every
  existing exchange. (#766, issue #761)
- In Toolgraph bundle mode, an upstream tool whose `tools/list` metadata
  carries a lone surrogate is now rejected as drifted instead of taking the
  whole catalog down. The contract fingerprint encodes its canonical JSON, and
  it is computed inside the bind loop over every tool of every connection, so
  the resulting `UnicodeEncodeError` escaped both call sites — the reload site
  catches only `(OSError, PolicyBundleError)` and the startup apply is outside
  that `try` — and failed every `tools/list` and `tools/call`, not just the one
  tool's. The reachable shape is metadata *drift*, which is exactly what the
  digest exists to detect: a bundle can only ever be published for clean
  metadata, since Toolgraph's own encoder raises on a surrogate too, but it
  keys on the tool name, so a tool crawled clean and later serving a surrogate
  binds by name and reaches the digest. Its digest now cannot match one no
  producer could have published, which is the fail-closed rejection this path
  is meant to produce. Clean metadata hashes byte-identically to the producer,
  so every existing bundle keeps binding exactly as before — the cross-repo
  golden-fixture test pins that. (#767, issue #761)
- An upstream response carrying a lone surrogate is delivered with that
  character escaped instead of being discarded. The MCP SDK decodes a legal
  `"\ud800"` escape out of the upstream's wire JSON into a raw code unit, and
  `TextContent(...).model_dump_json()` then refuses to serialize it — so an
  otherwise-successful response was lost to a serialization error. Such a
  character is undeliverable by any route, so escaping it is strictly better
  than losing the response around it.
  **Behavior change**: proxied content is now modified in this one case. A lone
  surrogate is replaced by the six literal characters `\ud800` (its JSON escape
  spelling) in tool response text, in `structuredContent` and in `_meta`.
  Content with no lone surrogate — everything else, including all CJK, emoji
  and astral characters — is returned byte-identically, so this is invisible to
  every well-formed response.
  The escape happens once at ingest rather than at each serialization site,
  which is also what keeps the compression budgets honest: they measure the
  length of a re-serialized payload, so escaping later would have made them
  count a string six characters shorter per surrogate than the one actually
  delivered. (#773, issue #761)
- The same escaping now covers replies from the LTM core, so a surrogate in a
  surfaced memory or in a review candidate no longer fails the STM tool
  response carrying it. Two entry points, and each is needed: the SDK decodes a
  surrogate off Core's wire into the text we read, and Core also returns JSON
  *inside* that text, where the six characters `\ud800` are a legal escape
  that survives text-level escaping and then decodes into a fresh code unit
  when that nested document is parsed. Clean replies are unchanged. (#774, issue #761)
- `mms import` skips a host entry it cannot store instead of aborting the whole
  import. A host config is plain `json.loads` with no character validation, so
  a legal `"\ud800"` escape reaches the registry writer as a code unit that the
  drift hash cannot encode and TOML cannot represent. That raise was uncaught
  and left **nothing** imported, so one malformed entry cost every clean entry
  beside it. Such an entry is now reported and skipped per entry, naming the
  offending field, and the server name via `repr`, but never a command,
  argument or environment value (those are routinely secrets and this text
  reaches CI logs) — the same refusal `mms add` and the discovery
  scan have made since #757/#758, now applied to the third create path. (#775, issue #761)
- The SQLite pending store is hardened against a lone surrogate reaching it in
  both directions, and the response cache and progressive store on the write
  path. `sqlite3` encodes text parameters to UTF-8, so the failure landed at
  `execute` time, where the caller logs it and leaves the response alone — the
  cost was a silently uncached response and a warning per call. A `\ud800`
  escape sitting in a stored row also decodes straight back into the code unit
  through a plain parse, failing at the next encode downstream rather than at
  the read; the pending store scrubs on read for that reason. With the ingest
  escaping above in place nothing should reach these in normal operation; they
  are hardened because their failure mode was bad out of proportion to its
  cause. The cache and progressive readers are closed further down this
  section. (#776, issue #761)
- The response cache and progressive store are now surrogate-safe on read as
  well as write, closing part of the gap #761 left when it hardened only the
  pending store. Both escape on write and then parsed with a plain
  `json.loads`, which decodes the six characters `\ud800` straight back into
  the code unit, so the value came back unencodable and raised at the next
  encode downstream rather than at the read. The progressive store's `__meta__`
  is a JSON document nested *inside* a chunk, so the backing store's own scrub
  never reached it.
  `ProxyCache` also stored a response body without escaping it. `sqlite3`
  encodes text parameters to UTF-8, so that raised at `execute`; the caller
  catches it and leaves the response alone, so the cost was a silently uncached
  response and a warning on every call rather than a lost one.
  Its **identifiers** are handled differently from its content, on purpose. The
  cache key now hashes `server` and `tool` through `errors="surrogatepass"`
  rather than the escaping helper, which is documented as non-injective and
  would have let one identifier's row answer for the distinct identifier
  spelled with those six literal characters. That closes the aliasing this
  change would otherwise have introduced; it does not make the key injective
  in general, and two older collision classes in the same derivation are
  tracked in #784. A `server`/`tool` that cannot be a SQLite text parameter
  now skips the store rather than being escaped into one, because an escaped
  name is unmatchable by `clear()` and aliases that same distinct identifier;
  `clear()` returns 0 for such a filter, which is what it now always matches,
  and `stm_proxy_cache_clear` escapes the filter it echoes back so the reply
  itself stays serializable. Clean values hash, store, read and clear exactly
  as before. (#782, fixes #781)
- A lone surrogate in `stm_memory_propose`'s own arguments no longer escapes as
  a traceback. The tool derives its idempotency key by hashing the client's
  `content` and `source_ref`, and that `.encode()` sits *above* the tool's
  `try`, so an unencodable code unit in either raised out of the tool instead of
  returning one of its structured `{"ok": false, "reason": …}` replies. A
  client-supplied `idempotency_key` skipped the hash but failed later and worse:
  all three go verbatim into the outbound `mem_do` params, whose SDK
  serialization refuses a surrogate, so it degraded to `candidate_submit_failed`
  — a reason naming Core for a request that never left. All three are now
  escaped at entry, so an ordinary value carrying a surrogate is delivered
  rather than refused: the character is escapable, and the surrounding limits
  are about size.
  **Behavior change**: `max_content_chars` and the 512/256 limits on
  `source_ref` and `idempotency_key` now measure the *escaped* form. One code
  unit becomes six characters, so a value packed with surrogates can now be
  refused where the raw length fit — with that field's own reason,
  `content_too_large`, `source_ref_too_large` or
  `idempotency_key_too_large`. This is deliberate,
  and it is the only denomination that holds on both routes: with
  `surfacing.use_daemon` enabled the daemon re-applies these same three limits
  to what is actually sent, and its refusal arrives as an opaque
  `candidate_submit_failed`. Measuring the raw form would have made a value
  near the limit succeed or fail depending on the transport. Payloads with no
  surrogate are unaffected — the escaping helper returns them unchanged and
  every limit behaves exactly as before.
  This is the request half of the tool whose response half #761 closed; it was
  left out of that issue deliberately, because a tool argument is not one of the
  ingest points whose escaping made the rest of `server.py` safe.
  (#778, fixes #777)

- The display escaping now reaches the CLI surfaces the #760 sweep left. The
  `mms host` re-stamp diff escaped the server name and the `Source:` line but
  rendered `command` and the env keys raw in all three branches; those lines
  reach `sync --plan` *and* the `--apply` confirmation prompt that authorizes
  removing registry entries, so a CR there overwrites the `[y/N]` the user is
  answering. The env keys are escaped inside `_format_env_keys_redacted`, their
  only renderer, and still after redaction, which alone decides what is shown.
  `mms project show`'s two no-marker branches rendered `cwd`, `cwd.name` and the
  git root raw — a path needs no hostile config to carry a lone surrogate, since
  a POSIX byte that is not valid UTF-8 decodes with `surrogateescape`. And
  `mms hook`'s preview rendered `rendered_block` raw, which embeds the
  source-checkout command; it is escaped at the render rather than on the
  field, since `new_text` is what gets written. The block is split on its
  structural newline before escaping — escaping first would collapse a
  fifteen-line preview into one line, and splitting with `splitlines()` would
  consume a hostile CR as a line break instead of showing it. All seven
  `HookInstallError` raises are covered by escaping at the two
  `ClickException` sites instead, so messages added later are too.
  Not covered, and tracked in #786: several more terminal renders of
  unvalidated values in these same modules — `last_imported` and the
  post-apply paths in `mms host`, `last_seen` and two exception boundaries in
  `mms project`, and the shared `_write_lock` messages.
  Not changed: the `args` list in that same diff line. `list.__repr__` already
  escapes every character this class covers — verified over all 1,114,112 code
  points — so routing it through the escaper too would only double-escape.
  (#785, fixes #780)

## [0.1.42] — 2026-07-25

### Upgrade notes

- Copy/paste hints now quote an interpolated config path, server name, backup
  path, or upstream `command` that requires quoting, where those values were
  previously emitted bare; a value needing no quoting renders
  byte-identically. (#742, #744)
- `mms tune`'s restore line now prints `cp -- <backup> <config>` — a literal
  `--` end-of-options terminator that was not emitted before. (#742)
- `mms remove`'s eject hint now prints
  `mms eject --config <active-config> -- <name>` instead of `mms eject <name>`,
  which on paste silently targeted the default
  `~/.memtomem/stm_proxy.json`. (#748)
- On Windows, the three hints that previously rendered with POSIX
  `shlex` quoting now render in cmd.exe form. (#747)
- On Windows, a hint token containing a cmd.exe metacharacter
  (`& | < > ^ ( )`) or `%` is now double-quoted where it was previously emitted
  bare, and an embedded `"` renders as `""` instead of `\"`. Tokens whose only
  special content is a space or tab, and empty tokens, keep the exact
  `subprocess.list2cmdline` rendering they already had. (#750)
- A `_shell_join` call whose argv carries CR, LF, or NUL now returns only the
  `# copy/paste hint unavailable: …` text, in place of everything it would have
  rendered — not just the offending value. Hints come in three shapes and lose
  different amounts of the line. A whole-command join loses the command
  entirely. A `mms doctor` hint embeds a joined `--config <path>` fragment, so
  a tainted path leaves the surrounding `mms <subcommand> …` text followed by
  the diagnostic. The project-scoped `claude mcp add-json` eject fallback
  composes two whole-command joins around a literal `&&`, so a `cd <path>` leg
  whose own path is clean still prints and can run on paste. See the Fixed
  bullet for the full scope. (#752)

### Fixed

- Copy/paste command hints are now rendered shell-safely instead of by bare
  f-string interpolation. `mms init`'s `Next:`/`Manage this config:` lines,
  `mms remove`'s eject hint, and `mms doctor`'s `--config` argument plus its
  `where.exe <command>` / `command -v <command>` probe hints route their
  interpolated values (config paths, server names, upstream `command` values)
  through the `_shell_join` helper, so a renderable value containing a space or
  shell metacharacter pastes as one argument. `mms doctor` quotes only the path
  token so the templates' literal `<name>`/`<prefix>` metavariables stay
  readable. **Behavior change**: at these sites a value that requires quoting
  now renders quoted where it was previously interpolated bare; a value needing
  no quoting renders byte-identically, and a value carrying CR/LF/NUL instead
  collapses to the #752 diagnostic below. (#744, fixes #743)
- The three hints that already quoted with `shlex.quote` — `claude mcp remove`,
  `mms tune`'s `cp` restore line, and `mms eject`'s manual `claude mcp add-json`
  hint (including its `cd <path> &&` prefix) — now go through `_shell_join` too.
  `shlex.quote` is POSIX-only: it single-quotes a Windows path's backslashes
  into a token cmd.exe cannot read, so the Windows hints were unpasteable.
  **Behavior change**: the `cp` restore hint gains a literal `--`
  end-of-options terminator and the server name and both paths are quoted when
  they require it, where they were previously interpolated bare (#742); on
  Windows these three hints change from POSIX single-quoted rendering to
  cmd.exe rendering (#747). (#742, #747; fixes #741, closes #745)
- `mms remove`'s eject hint now names the active `--config` and guards the
  server name with a `--` terminator, so pasting it restores the entry to the
  host from the config it was removed from rather than from the default path,
  and a leading-dash server name pastes as a positional instead of an option.
  **Behavior change**: the hint text changes for every user, from
  `mms eject <name>` to `mms eject --config <active-config> -- <name>`.
  (#748, closes #746)
- The win32 leg of the hint joiner is now cmd.exe-shell-safe, not merely
  argv-safe. `subprocess.list2cmdline` implements MS C-runtime argv quoting
  only, leaving the cmd.exe metacharacters `& | < > ^ ( )` unprotected in
  tokens without whitespace, so a legal NTFS path like `C:\a&b\cfg.json` split
  or redirected the pasted command. Such tokens are now double-quoted (with
  embedded `"` escaped as `""` to preserve cmd's quote parity), and a token
  containing `%` is quoted so metacharacters in an expanded `%VAR%` value
  cannot split the command. Documented residuals: a defined `%VAR%` still
  expands, and `!VAR!` under `cmd /v:on` is not defeatable by quoting.
  **Behavior change**: on Windows, a token containing `& | < > ^ ( )` or `%` is
  now quoted where `list2cmdline` left it bare, and a token containing `"`
  renders as a quoted span with `""` instead of `list2cmdline`'s bare `\"`.
  Everything else keeps its previous rendering byte for byte: a token whose
  only special content is a space or tab (asserted against `list2cmdline`
  itself), an empty token, and a plain backslash path each keep their old
  output under a regression test. POSIX rendering is untouched.
  (#750, fixes #749)
- A `_shell_join` call is now refused outright when its argv carries CR, LF, or
  NUL: on every platform it returns a fixed `# copy/paste hint unavailable: …`
  string in place of its entire rendering, so the raw value never reaches the
  output. At an interactive cmd.exe prompt a pasted newline is consumed as
  Enter even inside an open quoted span, submitting the truncated prefix as its
  own command, so quoting cannot fix
  that class; on POSIX `shlex` contains the newline but only as a multi-line
  paste that breaks the one-line hint, and NUL is unrepresentable everywhere.
  Config is plain `json.loads` with no character validation on server names,
  `command`, or env values, so an imported or hand-edited config could carry
  these into a hint.
  **Behavior change**: the guard covers what `_shell_join` renders, not the
  prose around it, and it replaces that call's whole output rather than
  scrubbing the offending value out of it. What survives depends on the hint's
  shape, of which there are three. A **whole-command join** — the registration
  hints, `mms init`'s lines, `mms remove`'s eject restore hint, `mms tune`'s
  `cp`, `claude mcp remove`, the user-scoped `claude mcp add-json`, and
  `mms doctor`'s `where.exe` / `command -v` probes — loses the whole command
  along with the tainted value. The **doctor fragment** joins only the
  `--config` path (`--config {join}`) and has commands built around the result,
  so a tainted path leaves `mms <subcommand> … --config` followed by the
  diagnostic. The **two-leg project hint** (the project-scoped
  `claude mcp add-json` fallback, `{join} && {join}`) is composed from two
  whole-command joins, so a tainted leg collapses while the other still
  renders — a clean `cd <path>`, config-derived rather than app-owned, can
  still execute on paste. No injected content survives into a pasteable
  command. `mms remove`'s surrounding `Note:` sentence still prints
  the server name verbatim — a display wart rather than a paste-execution
  surface, and out of scope for #751. The `#` prefix is a comment on bash, fish
  and POSIX sh, and elsewhere (interactive zsh, cmd.exe) an ordinarily-failing
  command lookup, with the documented residual that `#` can still resolve via
  an alias, function, command hash, or a planted `#.{cmd,bat,exe}` — the same
  residual the pre-existing `# Edit …` /
  `# Remove …` hints already carry.
  (#752, fixes #751)

### Changed

- Public docs now distinguish Claude Code auto memory and Codex local memories
  from memtomem Core LTM and STM surfacing, align native-hook guidance with
  Claude Code 2.1.121+ and Codex's documented PostToolUse `additionalContext`,
  and identify Core 0.3.12 as the planned schema-4 compatibility baseline.
  (#740)

## [0.1.41] — 2026-07-22

### Upgrade notes

- The response cache is upgraded to schema v4 and performs a one-time cache
  reset on first run after upgrade; a cache-hit now retains JSON-safe
  `structuredContent` and result `_meta`. `mms daemon status` and the daemon
  ping gain queue-telemetry fields in both human and JSON output. Opt-in
  Unicode token estimation and `_context_query` schema advertisement are both
  off by default (character-budget behavior unchanged). (#731)
- On a core reporting a non-RRF `score_scale`, surfacing now injects up to
  `max_results` memories per call where it previously filtered most or all of
  them out against an incommensurable `min_score` threshold; dedup and feedback
  demotion remain the quality controls. Set
  `surfacing.scale_gated_min_score=false` to restore unconditional filtering.
  (#730)
- On a bypass-capable core with server-side rerank enabled, surfacing scores
  now return on the RRF scale (`(0, ~0.033]`) that `min_score` and the
  auto-tuner are calibrated against; set `surfacing.rerank=none` to restore
  server rerank policy. (#726)
- With a compatible Toolgraph and the default `on_unreachable: open`, a typed
  backend outage now starts loudly degraded under STM-native rules instead of
  failing startup as a protocol error. (#736)
- `hook.daemon_timeout_seconds=inf`/`nan` is now a config `ValidationError`
  instead of an accepted value. (#722)
- Default daemon installs now write `surfacing_events` telemetry rows on the
  hook path; growth is bounded by the existing `stats_retention_days` /
  `query_retention_days` cleanup. (#723)

### Added

- Developer-first project routing and runtime controls for the proxy. `mms
  project route` previews and applies a project-selected registry entry with
  config locking, validation, backups, provenance, conflict protection, and
  idempotency (previews by default; never overwrites a name/prefix conflict or
  prunes routes). Opt-in Unicode runtime token estimation
  (`token_estimation_mode`, default `static` — character-budget behavior
  unchanged) resolves with proxy/server/tool precedence. `mms status` and `mms
  doctor` surface compression-tuning readiness. `_context_query` schema
  advertisement is available opt-in (disabled by default) and never forwards
  the proxy-only argument upstream. **Behavior change**: the response cache is
  upgraded to schema v4 so a cache-hit now retains JSON-safe
  `structuredContent` and result `_meta` (errors and mixed/non-text responses
  remain uncached); the upgrade performs a one-time cache reset. `mms daemon
  status` and the daemon ping now expose bounded queue telemetry, adding fields
  to both the human and JSON output. (#731)

- Surfacing now reads the score scale a compose-capable core names on the
  composed bundle itself (`score_scale`/`reranker` on the `context_compose`
  envelope, `context_compose` schema 4, core #1796, first available in the
  core release after v0.3.11). This closes the compose blind spot the
  `mem_search` score-scale work (#727) left open: STM stamps the scale onto
  the compose retrieved results (never pinned blocks), so the scale gate
  (#730), the definitive `score_scale_mismatch` diagnostic (#727), the
  relevance-bucket suppression, `surfacing_events` persistence, and
  `stm_surfacing_stats` all now cover the composed retrieval path, not just
  the legacy `mem_search` fallback. The two keys cross the hook-daemon wire
  additively (no `PROTOCOL_VERSION` bump, emitted only at the negotiated
  schema 4) and survive the surfacing cache. Dormant against every released
  core (schema ≤ 3 never carries the keys → all-`None` → today's behavior);
  the live effect requires a core release carrying #1796, a reinstall, and a
  daemon restart. The process-level `stm_surfacing_stats` `Score scale:`
  line now also reflects compose batches. (#734)

- Surfacing now suspends the RRF-calibrated `min_score` filter when the core
  names a foreign score scale. `min_score` (default 0.03) and the auto-tuner
  are calibrated against RRF fusion scores (`(0, ~0.033]`); on a batch whose
  core-reported `score_scale` (#727) is a known non-RRF label
  (`bm25`/`dense`/`none`/`rerank` — e.g. raw cross-encoder logits with a
  negative median), no fixed constant is meaningful, so the global/auto-tuned
  floor is not applied (results stay bounded by `max_results`) and auto-tune
  pauses: `maybe_adjust` skips the batch and the tuner's rating ratios count
  only feedback earned on RRF-stamped or unstamped surfacings. Per-tool
  `context_tools.<name>.min_score` pins always keep the filter active; the
  relevance-bucket tags (`[weak]`/`[related]`/`[strong]`) are suppressed for
  results stamped with a non-RRF scale (the `[min_score, 1.0]` band math only
  holds on RRF); the first suspended batch marks a lingering
  `score_scale_mismatch`/`score_ceiling_below_min` episode recovered, so the
  `score_scale_mismatch` diagnostic and `mms doctor`'s `ltm_score_scale` FAIL
  now occur exactly when the filter actually applies (pin present, or gate
  disabled). New `surfacing.scale_gated_min_score` bool
  (`MEMTOMEM_STM_SURFACING__SCALE_GATED_MIN_SCORE`, default `true`); set
  `false` to restore unconditional filtering. Unstamped batches (`compact`
  format, pre-#1781 cores, and compose bundles on a core older than the
  schema-4 stamp) and unrecognized labels behave exactly as before; #734 later
  in this release extends the scale stamp to the composed retrieval path on a
  schema-4 core, so the gate is no longer limited to the legacy `mem_search`
  fallback.
  **Behavior change**: on a core reporting a non-RRF scale, surfacing now
  typically injects up to `max_results` memories per call where it previously
  filtered most or all of them out on an incommensurable threshold — dedup
  and feedback demotion remain the quality controls. (#730)

- Surfacing now reads the score scale the core names in structured
  `mem_search` output (`score_scale`: `rrf`/`bm25`/`dense`/`none`/`rerank`
  plus the active `reranker` model ID, core #1781, first available in the
  core release after v0.3.11) and threads it through observability:
  every parsed result carries the scale (including across the hook-daemon
  wire and the surfacing cache), each `surfacing_events` row records it
  (additive nullable column, migrated in place), `stm_surfacing_stats`
  renders a `Score scale:` line plus a per-scale event distribution, and
  the below-threshold tripwire gains a definitive tier — when the core
  names a non-RRF scale while the ceiling sits under the RRF-calibrated
  `min_score`, STM fires `score_scale_mismatch` on first observation
  (no five-call streak) and `mms doctor` names the mismatch and the fix.
  Observability only: filtering, thresholds, and unreported-scale paths
  (`compact` format, older cores, and — until #734 later in this release —
  compose) behave exactly as before. (#727)

- Surfacing retrievals now ask the core to skip its cross-encoder rerank
  stage per call (core #1766, first available in the core release after
  v0.3.11). On a rerank-enabled core that stage is ~99% of retrieval latency
  (compose p50 4.2s vs 42ms bypassed) and blew the surfacing budget on every
  builtin call, while survival past the default `min_score` is measured
  identical either way — the bypass trades ranking precision, not result
  existence. New `surfacing.rerank` tri-state (`MEMTOMEM_STM_SURFACING__RERANK`):
  `false` (default) bypasses, `true` forces the server-configured rerank,
  `none` omits the parameter so server config decides. The parameter is only
  sent when the connected core advertises it in its `mem_search` tool schema
  (negotiated once per session, like the `result_format` downgrade), so on
  older cores every value degrades to today's behavior instead of tripping
  the server's argument validation and charging the circuit breaker.
  **Behavior change**: on a bypass-capable core with rerank enabled
  server-side, surfacing scores return on the RRF scale (`(0, ~0.033]`) —
  the scale `min_score` and the auto-tuner were calibrated against; set
  `rerank: none` to restore server policy. (#726)

### Fixed

- Aligned proxy CLI defaults and clarified `mms eject` recovery. The default
  STM proxy config path is now centralized across CLI modules, and `mms project
  route`'s runtime resolution stays consistent with its help output. An
  origin-less `mms eject` failure now lists the valid `--to` targets, and
  prune-backup hints render as a concrete retry command. (#732)
- Toolgraph stdio consults now recognize the producer's typed
  `backend_unavailable` MCP envelope and route it through `on_unreachable`;
  legacy, unknown, malformed, and contract errors remain on
  `on_protocol_error`. **Behavior change**: with compatible Toolgraph and the
  default `on_unreachable: open`, a backend outage now starts loudly degraded
  under STM-native rules instead of failing startup as a protocol error. (#736)
- A transient DB failure while closing a `score_scale_mismatch` diagnostic no
  longer leaves the persisted episode open until the next full mismatch cycle.
  The warning latch still re-arms immediately on a healthy observation, while
  the recovery UPDATE now retries on later healthy observations or
  scale-gated suspended batches until it succeeds. (#733)
- The daemon now hands the surfacing engine the time left in the client's
  deadline instead of letting that deadline cancel the engine from outside.
  `hook.daemon_timeout_seconds` (2.5s) is smaller than
  `surfacing.timeout_seconds` (3.0s), so on the daemon path every slow LTM
  search was aborted by the transport before the engine's own timeout could
  fire. That abort raised `CancelledError`, which bypasses the engine's
  `asyncio.TimeoutError` handler — the one place that records the
  `error_timeout` fault, logs the warning, and counts the failure toward the
  circuit breaker (#579). The result was an invisible failure loop: no fault
  rows, no log line, and a breaker that could never open, so every eligible
  hook call re-paid the full timeout and respawned the LTM stdio child. A slow
  LTM now trips the breaker as designed and shows up in
  `mms stats` / `surfacing_faults`. When queue and lock wait have already eaten
  the deadline, the daemon skips the LTM round trip entirely rather than
  starting one it must cancel mid-RPC. A surfacing call that times out inside
  the engine is also recorded as a `timeout` latency sample rather than a
  `success` one roughly the length of the whole budget, keeping the censored
  duration out of the percentiles `mms daemon status`'s timeout recommendation
  is derived from. (#719)
- Closed the race #719 left between the surfacing engine's own timeout and the
  daemon's outer deadline backstop. The engine now receives the client's
  deadline as an absolute monotonic point rather than a relative budget, and
  derives its window right before the LTM attempt — so its pre-timeout work
  (gate, query extraction, privacy scan) debits that window instead of silently
  eating the fixed response margin. The remaining gap was that the engine only
  *raised* its timeout once the LTM adapter it had just cancelled finished
  unwinding — an unbounded wait, since a stdio child can be slow to give up —
  which is what let the caller's backstop cancel the engine from outside first
  and skip the `error_timeout` fault row, the warning log, and the
  circuit-breaker increment that only the engine's own timeout path records
  (#579). The LTM operation is now shielded, so that abort lands the moment the
  engine's timer fires and the abandoned unwind is left to finish on its own
  (the adapter already expects a caller to leave mid-RPC and marks the session
  for lazy reconnect; shutdown waits a bounded moment for that cleanup rather
  than cancelling it a second time, and declines new attempts once too many
  cancelled operations are still unwinding — warning once per draining episode
  and refunding the rate-limit slot it claimed, since a refusal starts no LTM
  work). The engine also
  books its timeout off *which timer fired* — a flag set inside the timer
  callback, which the loop runs in scheduled order ahead of any backstop
  scheduled later — rather than off elapsed time, the caller's deadline, or a
  timeout scope's own expiry, none of which can tell "my timer fired first"
  from "my timer also fired, later, while something else was cancelling me".
  A cancellation that is not this call's own timeout is left unbooked, so a
  shutdown or a client hanging up never charges a healthy LTM a breaker
  failure. A window fully consumed by pre-work is booked without starting an
  LTM round trip that would be cancelled mid-RPC, and gives its rate-limit
  slot back the same way a refusal does. (#721)
- The daemon's admission check now rejects a `deadline_monotonic` it cannot
  actually enforce, answering `expired` instead of admitting the request:
  `NaN` compared `False` against the expiry check and reached
  `asyncio.timeout_at(NaN)`, `+inf` admitted with a backstop that can never
  fire, and an int too large for a float made the dispatch raise instead of
  respond. #721 fixed the same family in `_surface_deadline`; both sites now
  share one validation helper. The one configuration that could legitimately
  produce an infinite deadline is closed at the source:
  `hook.daemon_timeout_seconds` must now be finite (it becomes the client
  deadline as `now + budget`, so `+inf` is not a big budget but a deadline
  the daemon can never enforce — and would have every request rejected).
  **Behavior change**: `daemon_timeout_seconds=inf`/`nan` is a config
  `ValidationError` instead of an accepted value. (#722)
- Successful surfacing on the hook/daemon path now records a `surfacing_events`
  telemetry row, so `stm_surfacing_stats` / `mms stats` / `mms doctor` no
  longer report 0 events for a working hook path ("0 events" was previously
  indistinguishable from "0 surfacing" — only `seen_memories` and
  `surfacing_faults` were written there). Hook-path rows carry
  `server='builtin'` and a `sha256:` digest in place of the query (the daemon
  forces `persist_query_text=false`), and the injected block still advertises
  no `stm_surfacing_feedback` rating prompt. `hook.record_feedback_events` now
  gates only the rating prompt and feedback loop, not event persistence.
  **Behavior change**: default daemon installs start writing these rows;
  growth is bounded by the existing `stats_retention_days` /
  `query_retention_days` cleanup. (#723)

### Security

- Raised the declared `mcp[cli]` floor to `>=1.28.1` so a fresh install cannot
  resolve a version affected by CVE-2026-52869 and CVE-2026-52870 (fixed in
  1.27.2) or CVE-2026-59950 (fixed in 1.28.1). #728 moved the lockfile to
  1.28.1 to clear the `pip-audit` CI gate, but the published wheel resolves
  against the declared floor, not `uv.lock` — the previous `>=1.26.0` still let
  a downstream install pull a vulnerable `mcp`. The floor now matches the
  audited lock. (#737)

## [0.1.40] — 2026-07-15

0.1.39 was never published — the version was bumped and a changelog section cut,
but no tag, GitHub release, or PyPI artifact ever carried it. This release
supersedes it and contains everything that section described. If you have a
`0.1.39` wheel from a local build, it predates this release and is not a
released version.

### Upgrade notes

- `mms doctor` now exits nonzero on a dense-to-BM25 LTM degradation that
  previously only warned. Automation that gates on `mms doctor`'s exit status
  will start failing against a core whose configured dense retrieval has
  degraded — the diagnosis is the point, but the exit status is new. An
  intentional BM25-only configuration still exits zero with a warning. (#709)
- A `context_compose` response missing its negotiated top-level keys is now a
  fault rather than an empty result. A core that conforms to the negotiated
  schema is unaffected; against one that renamed or retyped a key, surfacing now
  reports `ltm_call_failed` and warns, where it previously reported
  `empty_results` and stayed silent. The warning fires once per surfacing engine
  and does not re-arm, so a later independent compose regression is counted but
  not re-warned. (#710)

### Added

- Added portable Toolgraph policy-bundle enforcement for the STM MCP gateway,
  including strict/review/explore profiles, list/call gates, contract-drift
  validation, and `mms gateway status`, `explain`, and `mode` operator commands
  (#701). Added a review-first gateway guide and a producer-owned cross-repo
  smoke contract (#703).
- Added `mms selection replay` for issue #468 (#698): read-only schema/join/cohort
  diagnostics over selection JSONL plus deterministic evaluation of the current
  eligibility filter and BM25 ranker on a packaged, sanitized 30-case corpus.
  The report evaluates 35 existing risk-weight combinations with safety-first
  train/validation/test gates and emits a config preview without applying it.
- Added `mms doctor --measure-ltm` warm-daemon search sampling and runtime-profile
  checks for missing ONNX/Korean extras and configured-versus-effective retrieval
  mode, with measured timeout recommendations (#709).
- Added a native Windows first-success path: cross-process state locking,
  PowerShell diagnostics, safe daemon-stop behavior, platform-aware Claude
  Desktop discovery, and absolute-Python MCP registrations. (#700)
- Added `mms init --demo --client auto|claude|codex|json|skip`, `--resume`,
  cache freshness presets, Codex registration, `CODEX_HOME` discovery, trusted
  project Codex configs, and stdio upstream `cwd` support. (#700)
- A catalog-wide policy-bundle bind failure now warns once per episode, naming
  the likely cause — a `tool_contract_digest` algorithm or stale-catalog drift
  versus a `toolgraph.server_name_map` mismatch — instead of silently withholding
  every tool under `strict`. `stm_proxy_health` reports the same diagnosis, with
  the unmapped/drifted split when the cause is mixed. Only STM-computed
  rejections count toward the diagnosis: a `DRIFTED`/`UNMAPPED` reason the
  producer declared in the bundle maps to the same reject code, so counting
  final codes would false-alarm on a catalog of deliberate denials. (#706)
- The gateway now warns once at adoption when the policy bundle looks substitutable,
  naming what an unprotected bundle exposes. The bundle is the gateway's only
  enforcement authority and is unsigned, so anyone able to write it — or rename any
  directory above it — decides what the proxy exposes. Scope: POSIX owner and mode
  bits only. It is a no-op on Windows, and extended ACLs are not evaluated, so a
  `0644` file carrying `everyone allow write` reads as clean — **silence is not an
  assurance of protection**. Advisory only: findings are logged and the bundle is
  still adopted. (#708)
- Added a Korean vibe-coding quickstart guide. (#699)

### Changed

- **Behavior change**: `mms doctor` now exits nonzero when a connected LTM has
  degraded from configured dense retrieval to BM25-only, while an intentional
  BM25-only configuration remains a warning and older cores without a runtime
  profile remain warning-only (#709).
- The packaged `policy-bundle.schema.json` is re-vendored byte-identical to the
  producer's copy, which now carries the contract as normative prose: `tool_key`
  uniqueness across `tools` (with `uniqueItems: true` backstopping exact
  duplicates only), consumer MAY-ignore notes for `created_at`, `risk_score`,
  `reason` on an eligible row, and `paths`, `graph_state` documented
  closed-by-design, and the producer's int-literal obligation for `generation`.
  Enforcement is unchanged — the runtime parser never read the schema. (#712)

### Fixed

- **Behavior change**: a `context_compose` response whose negotiated top-level
  `pinned`/`retrieved` keys are missing or not arrays is now a fault naming the
  schema version, on both the direct and shared-daemon routes. Previously each
  route defaulted to an empty list, so a core that renamed a key silently
  produced an empty bundle that surfacing classified as `empty_results` — a
  degradation indistinguishable from an empty namespace, past every fault
  counter. It is now classified `ltm_call_failed` and warned once per surfacing
  engine (the latch is per-instance and does not re-arm after a healthy
  compose). (#710)
- `mms register --client codex --replace-registration` no longer removes the
  existing registration before knowing it can be rebuilt. It captures
  `codex mcp get --json` first and refuses to remove a registration
  `codex mcp add` cannot reproduce exactly; when the replacement add fails it
  attempts to restore the previous one and reports whether that restore
  succeeded. Codex has no `.mcp.json` fallback, so the previous remove-then-add
  could leave no registration at all. Rollback is an attempt, not a guarantee:
  a restore can itself fail, and the command says so rather than implying the
  old registration survived. (#705)
- New MCP and native-hook registrations now pin a shared-daemon runtime policy
  with ordered surfacing/hook deadlines instead of depending on host environment
  inheritance. Existing registrations remain keep-by-default; explicit refreshes
  preserve unrelated environment and host fields, and legacy inline-`env` hook
  commands migrate to portable runtime flags (#709).
- Score-scale recovery persistence now writes once per healthy transition instead
  of committing on every healthy search, while retaining restart recovery and
  re-arming after a below-threshold observation (#709).
- Short-lived MCP sessions now keep task groups owned by the serving task and
  close reconnect owners before shutdown, eliminating Python 3.13 AnyIO
  cancel-scope warnings without changing long-lived daemon behavior (#709).
- Failed Codex MCP registration now exits nonzero and reports `ok: false` in
  JSON setup output, preventing automation from treating an unusable setup as
  successful (#702).
- Corrected public configuration, surfacing, MCP-tool, and notebook guidance to
  match the v0.1.38 runtime contracts and keep copy/paste examples executable.
  (#697)

## [0.1.38] — 2026-07-14

### Upgrade notes

- The local daemon protocol is now v7. Upgrading may briefly leave one v6 and
  one v7 daemon, plus their warm LTM children, running for the same logical
  configuration. With the default 900-second idle timeout the v6 daemon exits
  naturally; pinned daemons (`idle_timeout_seconds=0`) remain until
  `mms daemon stop --all`. (#694)

### Added

- Context-compose schema 3 preserves budgeted adjacent chunks from compatible
  cores across direct and shared-daemon routes. Schema 2 remains supported for
  scoped Pinned Context without a visible context-window guarantee. (#694)
- Schema 3 window requests receive a larger wire-only retrieval budget while
  the configured model-injection limit remains unchanged. (#694)
- Added a copy/paste reviewed-project-resume guide covering project-local
  Pinned Context, automatic surfacing, nearest-neighbor previews, and the
  separate review-first proposal boundary. (#694)

### Changed

- Daemon protocol v7 negotiates a client maximum and selected compose schema
  per response. The protocol bump deliberately prevents a stale v6 daemon from
  silently suppressing schema 3 until restart. (#694)
- Schema 3 decoding now retains at most ten adjacent chunks per direction,
  preserving the nearest chunks and ignoring malformed overflow that STM will
  never render. (#695)
- Core compatibility advisory now pins 0.3.8 legacy, 0.3.9 schema 2, and 0.3.10
  schema 3 as separate scheduled cells. Its schema 3 cell also runs the
  reviewed-project-resume core CLI and candidate-review contract in a temporary
  Git project. (#695)

## [0.1.37] — 2026-07-13

### Upgrade notes

- The local daemon protocol is now v6. Finite-idle older daemons exit naturally;
  pinned stale daemons can be removed with `mms daemon stop --all`. A brief
  one-child-per-version overlap is possible during upgrade.
- The inactive bundled INDEX surface has been retired. `stm_index_stats` is no
  longer advertised and the standalone pipeline is CLEAN → COMPRESS → SURFACE;
  integrations must use an explicit, capability-negotiated LTM contract. (#690)

### Added

- Standalone `mms` surfacing can opt into the shared local daemon with
  `MEMTOMEM_STM_SURFACING__USE_DAEMON=true`. Search, scratch context,
  and helpful-feedback boosts share one daemon-owned LTM connection per
  matching config, while each proxy keeps its feedback/cache/tuning state.
  Missing or busy daemons fail open without spawning a private child.
  Daemon admission also converts an unexpected operation exception into a
  logged `unavailable` response; hook surfacing already catches its own
  exceptions and continues to fail open. (#689, issue #688)
- Capability-negotiated LTM integration now supports pinned-first context
  bundles and opt-in review-candidate submission. Compatible cores advertise
  `context_compose` / `candidate_propose` through `mem_do(action="version")`;
  legacy cores retain the existing structured/compact search path. Formation
  is disabled by default and never falls back to a direct durable write (#691).
- Daemon protocol v6 carries schema-bound context-compose scope and
  candidate-proposal operations without sharing mutable MCP session handles
  between proxy clients (#691).

### Fixed

- Context composition now requires `context_compose` schema 2 and preserves
  per-tool/default namespace plus context-window settings across direct and
  shared-daemon routes. **Behavior change**: schema 0/1 cores use legacy search;
  an advertised schema 2 failure remains visible as an LTM dependency fault
  instead of being hidden by a second search request (#692).

### Docs

- Reorganized the public documentation around a shorter first-success path,
  task-oriented guides, and split CLI/configuration references while keeping
  the existing documentation URLs compatible. Corrected native-hook host
  paths, CLI signatures, configuration-source boundaries, and previously
  undocumented public settings. (#687)
- Corrected the standalone pipeline after #690 retired the inactive bundled
  INDEX surface, qualified the token-reduction claim as workload-dependent,
  and added reproducible use-case boundaries for compression, caching, and
  surfacing (#691).

## [0.1.36] — 2026-07-12

### Upgrade notes

- Repeated healthy LTM searches whose candidates remain below `min_score` now
  emit and persist a score-scale diagnostic after five consecutive non-empty
  misses. STM does not lower `min_score` automatically; check whether the LTM
  is running without embedding extras or the configured threshold is
  intentionally high. (#684)

### Fixed

- Repeated healthy LTM searches whose candidates all score below the active
  `min_score` now produce a durable score-scale diagnostic after five
  consecutive non-empty misses. `mms stats` warns that the LTM may be running
  single-leg/BM25-only (or that the configured threshold may be intentionally
  high) without silently lowering the threshold. **Behavior change**: this
  previously silent `no_results_score` pattern now emits one warning per
  detected episode and appears in the on-disk stats summary. (#684, issue #672)

### Docs

- Expanded the optional toolgraph setup guide with a concrete
  `server_name_map`, an upstream-direct crawl recipe, and accurate
  `TOOL_NOT_FOUND` troubleshooting guidance. (#685, issue #652)

## [0.1.35] — 2026-07-12

### Upgrade notes

- Reinstall legacy Claude hooks so the generated command includes
  `--host claude`. Bare legacy `mms hook` registrations now fail safe by
  disabling native output replacement because auto-detection cannot reliably
  distinguish Claude from Codex. (#682)
- Large-context models no longer raise configured surfacing budgets to 5000
  characters / 5 results; `max_injection_chars` and `max_results` are now hard
  ceilings. Increase those settings explicitly to retain the larger budget.
  (#678)
- Upstream `isError` results now retain their complete MCP result envelope
  instead of becoming text-only `ToolError` responses. Consumers that assumed
  text-only errors should handle non-text content, `structuredContent`, and
  `_meta`. (#676)
- Explicit `_context_query` values and per-tool `query_template` output now
  obey `min_query_tokens`; raise the query length or lower that setting when a
  short non-sensitive query must still reach the LTM. (#676)

The surfacing/compression hardening below landed as tracking issue #676
(commits pushed directly to `main`) plus its follow-up PRs #677–#679.

### Added

- The surfacing size gate now measures the **cleaned, pre-compression**
  upstream response against `min_response_chars`, so compressing a large
  response before surfacing can no longer drop it under the gate. An
  agent-supplied `_context_query` is treated as an intentional retrieval and
  bypasses the size gate entirely; a per-tool `query_template` does not (the
  gate runs before query extraction). (#676, docs #679)

### Changed

- Hardened native-tool PostToolUse integration with explicit host capabilities
  (Claude surfacing plus safe opt-in Bash replacement, Codex surfacing-only,
  Cursor/Kimi metrics-only), a 65% minimum-retention compression guard, current
  Kimi paths/tool names, strict hook ownership recognition, and refusal to
  overwrite malformed host config structures. Daemon protocol v3 now carries
  an end-to-end monotonic deadline, bounds admitted requests, and does not idle
  down while a surface request is active. (#682)
- Model-context scaling of the surfacing injection/result budgets
  (`max_injection_chars`, `max_results`) is now a one-directional clamp: the
  configured value is a hard ceiling and only small-context consumer models
  (≤32K tokens) shrink it, to 1500 chars / 2 results. Mid- and large-context
  models receive the configured value unchanged, so budgets are now monotonic
  in context-window size. **Behavior change**: the previous large-context tier
  (>200K tokens) returned `max(configured, 5000 chars / 5 results)` — it could
  raise a small configured budget *up* to 5000/5. It now returns the configured
  value, so a >200K-token consumer model whose configured budget is at or below
  5000 chars / 5 results — **including the defaults (3000 chars / 3 results)** —
  now gets that configured value instead of being bumped to 5000/5. Budgets
  configured above 5000/5 were already returned unchanged; the ≤32K and
  32K–200K tiers are unchanged from the previous release. (#678)
- **Behavior change**: an upstream `isError` tool result is now proxied back as
  its full `CallToolResult` envelope — non-text content, `structuredContent`,
  and `_meta` preserved — instead of being collapsed into a text-only FastMCP
  `ToolError`. (#676)
- LTM dependency failures during surfacing (upstream `isError`, transport /
  call errors, and malformed or empty-content responses) now count toward the
  surfacing circuit breaker, so a persistently broken LTM opens the breaker
  instead of silently passing responses through untouched; a genuine empty
  result set is not counted as a failure. (#676)
- **Behavior change**: an explicit `_context_query` and a per-tool
  `query_template` are now subject to the `min_query_tokens` floor, the same as
  heuristic queries — previously they were used verbatim. A query below the
  floor is skipped (`no_query`) unless it contains sensitive content (which is
  hashed and still used). (#676)

### Fixed

- Only memories actually present in the injected block — after the id-display
  gate and injection-size truncation — are committed to feedback, session /
  cross-session dedup, and the surfacing webhook. A memory whose id cannot be
  rendered as a copyable token is now delivered as an id-less bullet and
  committed once, rather than dropping the whole block (all non-displayable) or
  re-surfacing on every subsequent call (mixed with displayable ids). (#676,
  #677)
- Selective compression keeps single-section documents losslessly retrievable
  through follow-up reads instead of plain-truncating them, and repeated
  Markdown headings / colliding dotted JSON paths no longer overwrite each
  other in the chunk map. (#676)
- Selective and progressive pending-selection eviction are scoped by format, so
  one strategy's TTL / size eviction no longer discards the other's entries
  from the shared store. (#676)
- A response whose background INDEX / EXTRACT work failed or is still
  unresolved is not written to the response cache, so a later cache hit (which
  bypasses those stages) cannot strand the ingestion work — it is retried on
  the next live call. (#676)
- Auto-tuning no longer re-applies the same `min_score` adjustment on repeated
  calls when no new feedback has arrived: within a process, a per-tool
  watermark over the durable feedback counts short-circuits the tuner, so a
  tool's threshold no longer drifts toward its bound just from being surfaced
  again. (The watermark is in-process, so the first tuner pass after a restart
  may still apply one adjustment.) (#676)
- Session-context (scratch) retrieval during surfacing is capped at 0.5s, so a
  stalled scratch dependency can no longer consume the whole surfacing timeout
  and suppress otherwise-valid LTM memories. (#676)

### Security

- Sensitive request context (credentials / PII detected in the extracted query)
  is replaced with a stable `sha256` digest before it is sent to the remote LTM
  as a search query, so raw secrets never leave the proxy while cache and
  cooldown behavior are preserved. (#676)
- Surfacing feedback now verifies the rated `memory_id` belongs to the cited
  surfacing event before recording it, rejecting mismatched pairs. (#676)

## [0.1.34] — 2026-07-12

### Upgrade notes

- **Background LTM warm-up is enabled by default** (#664, #671): server and
  daemon startup now launches a best-effort, host-owned LTM warm-up task so
  the usual ~9s child/model cold start is paid before the first surfacing
  call. It never blocks the proxy MCP initialize handshake, and lazy start
  remains the retry path after failure. Set
  `MEMTOMEM_STM_SURFACING__WARMUP_ENABLED=false` when spawning one LTM child
  per proxy process is undesirable, such as with many short-lived proxies.

### Added

- Background LTM warm-up at server/daemon startup, controlled by the new
  `surfacing.warmup_enabled` setting (default: `true`). (#664, #671)
- Durable surfacing fault counters (#666): timeout / breaker-open / degraded-LTM
  skips now persist day-aggregated to `surfacing_faults` in the feedback DB,
  and `mms stats` renders them with a warning line — previously these signals
  lived only in per-process memory (`stm_surfacing_stats`), so a surfacing
  pipeline dead on LTM timeouts for days looked merely quiet from the CLI.
  Rows share the `stats_retention_days` sweep.

### Security

- Surfaced memory fields are now serialized as inert, single-line Markdown
  data before injection. Control/bidi characters, HTML delimiters/entities,
  Markdown delimiters, and Unicode compatibility confusables can no longer
  create a second `<surfaced-memories>` boundary. Invalid memory ids omit only
  the copyable id token; feedback for the surfacing remains available.
  ([GHSA-43hx-xm7w-3mhj](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-43hx-xm7w-3mhj))
- LTM recovery is generation-aware and shares exactly one reconnect flight per
  dirty session. Caller cancellation no longer aborts a reconnect for other
  waiters, and cancellation during any post-reconnect retry dirties only that
  new session generation.
  ([GHSA-72jh-722p-rqr3](https://github.com/memtomem/memtomem-stm/security/advisories/GHSA-72jh-722p-rqr3))
- Raised runtime and optional-extra dependency floors to patched versions.
  Locked runtime and extras audits are now blocking CI and release gates;
  the full development closure remains advisory. (#673)

## [0.1.33] — 2026-07-11

### Upgrade notes

- **Per-server retry/timeout/cache knobs now hot-reload** (#660): `max_retries`,
  `call_timeout_seconds`, `overall_deadline_seconds`, reconnect delays,
  `cache`, and `cache_ttl_seconds` previously froze at connect time; they are
  now read per call from the hot-reloaded config. Connection-affecting edits
  (`transport`/`url`/`headers`/`command`/`args`/`env`) reconnect live on the
  next uncached call. `prefix` and `circuit_*` stay restart-only.
- **`connect_timeout_seconds` is now an end-to-end connect/discovery
  deadline** (#660): one shared budget over transport entry, MCP
  `initialize()`, and `tools/list` — previously only `initialize()` was
  bounded, so a hung connect or stalled discovery blocked forever.
- **One-time response-cache wipe on first start after upgrading** (#659,
  #655): the cache narrows to envelope-safe rows (successful, text-only, no
  `structuredContent`/`_meta`) and the key gains the call's `_context_query`
  plus a compression-config fingerprint; both changes bump the cache schema,
  purging existing rows once (entries repopulate on use).
- **Non-text upstream errors now surface as tool errors** (#659): previously
  they were returned as successful non-text responses.
- **New config files write `"tool_annotation_policy": "strict"`** (#658):
  fresh setups cache only tools declaring `readOnlyHint: true`. Existing
  configs keep the `conservative` default and are never retro-migrated;
  loading one logs a migration advisory.
- **`mms add` rejects a duplicate `--prefix`** (#654): exit 1 with the config
  file untouched, instead of warning and saving a config the runtime
  validator then refuses to load.
- **Registration aborts on a corrupt `.mcp.json`** (#653): `mms init` /
  `mms register` now fail with exit 1 and leave the file byte-identical,
  instead of "succeeding" by overwriting it with only the memtomem-stm entry.

### Added

- `mms doctor` — one read-only diagnostic pass over the whole setup:
  config file presence, JSON validity, schema validation, per-transport
  required fields, prefix conflicts (same shared validators the server's
  load path enforces), a staged connection probe per upstream, the
  cache-policy advisory, and the LTM probe. Each check prints
  `PASS`/`WARN`/`FAIL` with a runnable `next:` command; exit code is 1 on
  any FAIL and 0 on WARN-only, making doctor the scriptable success gate
  for a fresh install. The LTM check never FAILs — an unconfigured or
  unreachable LTM only disables memory surfacing, not the proxy core. (#661)
- Staged probe results in `mms health` / `mms add --validate`: a failing
  upstream now reports the last stage that completed (`configured →
  transport connected → MCP initialized → tools discovered`) instead of a
  bare boolean, so a dead binary, a broken MCP handshake, and a failing
  `tools/list` are distinguishable. `health --json` server entries gain
  additive `stage` / `failed_stage` / `transport` keys (existing
  `connected` / `tools` / `overflowing` / `error` fields unchanged). (#661)
- Live reconnect for connection-affecting per-server config edits.
  Hot-reloaded changes to `transport` / `url` / `headers` / `command` /
  `args` / `env` (and `connect_timeout_seconds` on network transports) are
  now applied on the next uncached call to that upstream: the replacement
  connection is fully established first, then swapped in and the old one
  closed. If the edited config can't connect, the old connection keeps
  serving and the failed edit is attempted once — not per call — until the
  config changes again. Reconnects (including failure-triggered ones) now
  read the current config snapshot instead of the connect-time one.
  **Behavior change**: per-server retry/timeout/cache knobs (`max_retries`,
  `call_timeout_seconds`, `overall_deadline_seconds`, reconnect delays,
  `cache`, `cache_ttl_seconds`) previously froze at connect time; they are
  now read per call from the hot-reloaded config, as the docs' hot-reload
  table already promised. A successful config-change reconnect also closes
  the upstream's circuit breaker, so a fixed `url` isn't fast-failed by the
  old config's failure streak. `prefix` and `circuit_*` stay restart-only.
  (#660)
- **Behavior change**: `connect_timeout_seconds` is now an end-to-end
  connect/discovery deadline — one shared budget over transport entry
  (process spawn / HTTP connect), MCP `initialize()`, and the `tools/list`
  discovery call, applied identically at first connect and every reconnect.
  Previously only `initialize()` was bounded, so a hung TCP connect or a
  stalled `tools/list` blocked forever; a slow phase also no longer grants
  later phases a fresh window. For `sse` / `streamable_http` the value is
  additionally passed to the SDK client factory as its HTTP connect
  `timeout=` (the stream read timeout stays at the SDK default). The
  per-upstream timeout contract (connect/discovery vs per-attempt
  `call_timeout_seconds` vs `overall_deadline_seconds`) is now documented
  in `docs/configuration.md`. (#660)
- MCP result-envelope preservation through the proxy. tools/list now
  advertises the upstream tool's `outputSchema` and `_meta`; call results
  carrying `structuredContent` or result-level `_meta` return them verbatim
  (text content is still compressed — clients consuming `structuredContent`
  get full fidelity), and content-block order is preserved (the processed
  text is reinserted at the upstream's first-text position instead of
  always leading). **Behavior change**: the response cache narrows to
  envelope-safe rows — only successful, text-only responses without
  `structuredContent`/`_meta` are stored (errors and non-text responses
  were already uncached) — and the cache schema bump wipes existing rows
  once on first start after upgrading (one-time cold start; entries
  repopulate on use). (#659)
- **Behavior change**: new config files are created with an explicit
  `"cache": {"tool_annotation_policy": "strict"}` — `mms init`, `mms add`
  against a missing config, and `mms add --from-clients` all write it, so
  fresh setups cache only tools that declare `readOnlyHint: true`. The
  schema default stays `conservative`: existing configs without the key
  keep their behavior and are never retro-migrated, but loading one now
  logs a one-line migration advisory (also shown by `mms config validate`;
  suppressed when the cache is disabled or an env override sets the
  policy). The per-tool / per-server `cache: true` override is the
  strict-mode allowlist for un-annotated read-only tools — no new setting.
  (#658)
- `mms add --header KEY=VALUE` (repeatable) registers HTTP headers for
  `sse` / `streamable_http` upstreams. Headers now also flow through
  `--from-clients` / `mms init` import discovery and the `mms add
  --validate` / `mms health` probes — previously the CLI dropped them
  everywhere even though the config schema and runtime transport already
  supported them, so header-authenticated servers failed import and probe.
  Header values are stored in plaintext in the config file (0600 perms);
  `--json` outputs mask them. `--header` with `--transport stdio` is
  rejected (`header_requires_http`). (#656)

### Fixed

- Probe failure messages no longer echo configured secrets. Upstream and
  LTM probe errors rendered by `mms health` / `mms doctor` /
  `mms add --validate` / import flows are sanitized against the server's
  own `env` and `headers` values and URL credentials (longest-first,
  empty-safe replacement) before display — previously an upstream
  exception that embedded an Authorization header (e.g. a 401 body)
  reached the terminal and `--json` output verbatim. (#661)
- **Behavior change**: a non-text-only (or empty-content) upstream error
  now surfaces as a tool error. Previously the no-text passthrough
  early-return ran before the `isError` check, so such an error was
  returned to the client as a successful non-text response; it now raises
  with a `[upstream error: non-text error content]` placeholder message
  and is recorded as an upstream error in the metrics. (#659)
- `mms add`'s `invalid_env` diagnostics no longer echo the raw `--env`
  argument: a malformed pair (`--env =tok`, or a bare token missing `KEY=`)
  is likely a stray credential, and both stderr and the `--json` error
  payload are routinely piped to CI logs. The messages now name the 1-based
  argument position instead. The dangerous-key diagnostic still names the
  offending KEY (keys are not secret-bearing). Mirrors the `--header`
  diagnostics in #656. (#657)
- **Behavior change**: the response-cache key now includes the call's
  `_context_query` and a fingerprint of the resolved compression settings.
  The cache stores the *compressed* body, and compression is query-aware
  (BM25 relevance budgets) and config-dependent — previously the same
  tool+args under a different query context, or after a compression-setting
  hot reload, was served a body compressed for another query / under old
  settings. Consequences: a one-time full cache purge on first start after
  upgrade (key schema v2, tracked via SQLite `user_version`); callers passing
  a per-turn-varying `_context_query` re-fetch instead of hitting the cache;
  compression-config changes immediately stop old rows from being served.
  (#655)
- **Behavior change**: `mms add` now rejects a duplicate `--prefix` (exit 1,
  `duplicate_prefix` in `--json` mode, config file untouched) instead of
  warning and saving a config the proxy's runtime validator then refuses to
  load. The interactive prefix prompts (`mms init`, `add --from-clients`)
  re-prompt on a colliding prefix. Prefix format/uniqueness rules now live in
  one shared module (`proxy/prefixes.py`) used by both the CLI pre-save
  checks and the runtime `ProxyConfig` validators, so the two sides cannot
  diverge again. (#654)
- **Behavior change**: client registration (`mms init` / `mms register`) now
  aborts when the target directory's `.mcp.json` cannot be parsed or merged,
  instead of overwriting it. The writer fell back to `{}` when the existing
  file was unreadable or invalid JSON — the subsequent write silently
  discarded every registration already in the file — and replaced a
  valid-but-wrong-shape top level or `mcpServers` wholesale. Registration now
  fails with exit 1 and leaves the file byte-identical, reporting the JSON
  parse position and a recovery hint; a missing file still creates a fresh
  one, and a valid file still merges, preserving sibling registrations and
  unknown top-level fields. (#653)

## [0.1.32] — 2026-07-05

### Upgrade notes

- **Daemon file logging is now hardened and rotating** (#626): the detached
  daemon's `stm-daemon.log` moves onto the shared private handler, gaining
  `0o600`/`0o700` permissions and 2 MiB × 3 rotation it lacked; a file-open
  failure there now propagates instead of degrading (stdio is `DEVNULL`, so
  the file is the only crash trace). A malformed `MEMTOMEM_STM_LOG_LEVEL` now
  raises loudly at server startup instead of silently falling back to
  `WARNING`.
- **Per-upstream circuit breaker is on by default** (#620): after 3
  consecutive failed calls an upstream's tools fail fast with `circuit_open`
  for up to 60s instead of each call burning the full retry/deadline budget.
  Set `circuit_max_failures: 0` on an upstream to restore the old
  always-retry behavior.
- **Embedding-scorer compression moved off the event loop** (#628): with an
  embedding relevance scorer configured, compression now runs on a worker
  thread so one slow endpoint no longer stalls concurrent calls. The default
  BM25 path is byte-identical; per-call semantics are unchanged.
- **`mms status` no longer prints per-server rows** (#645): status is now a
  config summary; per-server detail (including the surfacing toggle) lives in
  `mms list`, which gains a SURFACING column. Scripts scraping status's human
  `compression=` / `surfacing=` lines must switch to `mms list` or
  `mms status --json` — the JSON shape is unchanged apart from two additive
  keys (`server_count`, `pruned_count`).

### Security

- **CI supply-chain hardening** (#627, issue #609) — the release pipeline was already hardened (PyPI Trusted Publishers OIDC, least-privilege `id-token: write`), but CI itself had no supply-chain defenses. Every workflow `uses:` ref is now pinned to a full commit SHA with the version tag in a trailing comment (previously mutable tags — `@v4`, `@release/v1` — which a compromised upstream repo can move silently); `ci.yml` and `release.yml` gain a top-level `permissions: contents: read` baseline (jobs with elevated needs — `bench_qa_pr_comment`, `publish` — already carry job-level blocks, which fully replace the top level); a new `.github/dependabot.yml` covers the `github-actions` and `uv` ecosystems weekly with minor/patch updates grouped (Dependabot maintains SHA pins natively, and the existing `dependabot[bot]` CLA allowlist entry becomes functional); and a new advisory `audit` CI job runs `pip-audit` against the exported lockfile (`continue-on-error: true`, mirroring the mypy convention — the current baseline has known CVEs in transitive dev deps, so it starts advisory; promote to required once Dependabot cleans the baseline). CI/infra only — no runtime code touched.

### Added

- **`--json` result summaries for the mutating CLI commands** (#644, issue #614) — `mms add` / `remove` / `prune` / `eject` only spoke human text, so scripting them meant scraping colorized output; the read-only commands (`status`/`list`/`stats`/`health`/…) have taken `--json` for a long time. Each now emits a single JSON result document on stdout with a shared envelope: `action` + `ok` on every payload, `error` (stable snake_case code) + `message` on failures, all keys always present. Following the `mms host sync --json` precedent, `--json` is an output format, not consent: `remove`/`prune`/`eject` without `--yes` (and not `--dry-run`) refuse with exit 2 and a `confirmation_required` envelope instead of prompting — even on a TTY — and the eject secret gate fails the entry at plan time rather than confirming. stdout stays pure JSON (human stdout lines move into the payload or `warnings`; stderr diagnostics unchanged); operational failures keep exit 1. Secrets stay out: `add`'s `server` block is redacted like `list --json`, and eject never serializes the captured host original into `plan` rows (`failed[].hint` embeds the restore payload exactly like the existing stderr fallback hint — treat failed-eject `--json` output like the config file). `init` deliberately stays without `--json` — it would need a fully non-interactive wizard first. `add --json --from-clients` is a usage error (interactive selection flow).
- **`mms tune` — preview and apply per-tool tuning recommendations** (#642, issue #615) — `stm_tuning_recommendations` computes per-tool `max_result_chars` / `compression` suggestions but ended with "apply manually to `stm_proxy.json`", leaving the user to hand-edit the nested per-tool override block — exactly the error-prone step the recommendations were meant to remove. `mms tune` runs the same `CompressionTuner` analysis offline against the on-disk metrics/feedback stores (no running server needed; a preview never creates the DB files) and renders the `tool_overrides` diff it would write; `--apply` writes the accepted overrides through the raw-dict load/save path (unknown keys survive) under the config write lock, after snapshotting the config to a timestamped `stm_proxy.json.bak-<UTC>` slot (mode 0600, non-clobbering) — a running proxy hot-reloads the file, so the echoed one-command `cp` restore is the safety net. Selection is per `(server, tool)`: `--yes` applies all, a TTY gets the enter-to-toggle picker with everything pre-selected (`MMS_NO_TUI` degrades to per-tool confirms), and non-TTY without `--yes` errors loudly. Colliding tuner actions are merged before writing (`compression` last-wins — agent-reported feedback beats the latency pin; `max_result_chars` takes the numeric max), the mutated dict is schema-validated before anything is written (never produce a config a running server silently ignores, #611), and recommendations for upstreams present only in metrics (env-defined / renamed) are reported as skipped rather than written. `--since-hours` / `--tool` mirror the MCP tool's parameters; `--json` emits the preview for scripting.
- **Observability discoverability hints — data source, hidden tools, inert INDEX** (#641, issue #613) — three gaps in an otherwise strong observability surface let a user reach a wrong conclusion or miss tools entirely; all pure presentation, no counter semantics change. (1) `mms stats` reads only the on-disk stores while `stm_proxy_stats` reports live in-memory counters (cache hits/misses, latency percentiles, reconnects, RPS, progressive and hint events — never persisted), so comparing the two silently diverged with the caveat buried in the command docstring; the human output now carries a `Data   :` line and `--json` a `data_source` key naming the on-disk source and pointing at the live MCP tool. The divergence is structural (those counters are never written to disk), not a flush lag, so there is nothing to reconcile. (2) 9 of the 13 observability tools are hidden behind `advertise_observability_tools` (default off) with no runtime hint they exist; `mms health` now appends `"9 observability tools hidden; set MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true to expose them"` (plus `obs_tools_hidden`/`obs_tools_hint` JSON keys), driven off the same `_should_advertise_obs_tools()` signal that gates registration and counting a new `_OBSERVABILITY_TOOL_NAMES` source-of-truth tuple so the number can't drift. The hint lives on `mms health` (a CLI command, always available) rather than `stm_proxy_health` because that MCP tool is itself gated — it is unreachable over MCP in the exact flag-off state where the hint would apply. (3) `stm_index_stats` returned the generic "No INDEX activity recorded" message even when the INDEX stage is structurally unwired (the bundled `mms` server passes no index engine, #288) — indistinguishable from wired-but-idle; a new public `ProxyManager.index_engine` accessor (parity with `selection_log`) lets the tool render a distinct `"INDEX stage inactive in this server (no index engine wired) — see #288."` instead. This only improves the message — it does not pre-empt the #288 retire-vs-wire decision.
- **Per-upstream circuit breaker on the proxied `call_tool` path** (#620, issue #608) — SECURITY.md has claimed "per-upstream circuit breaker isolates failures" since the resilience section was written, but the upstream fetch path had none: a persistently-failing upstream was retried on every call, each caller paying the full retry/deadline budget (default up to 180s) indefinitely, with no fast-fail and no isolation beyond the shared timeouts. Each upstream connection now carries its own `CircuitBreaker` (the same 3-state pure-read primitive the surfacing engine and LLM compressor/extractor already use, #600). Failure semantics: **one count per call, not per attempt** — only a call that exhausts its retry/deadline budget on a transport fault or timeout counts (the three terminal exits: retries-exhausted/replay-unsafe, overall-deadline exceeded, and a mid-loop reconnect failure); any completed round-trip records success — a tool `isError` result and a JSON-RPC protocol error (-326xx) both prove the upstream replied, so both reset the failure streak — while a programming/internal exception (no round-trip) does neither. After `circuit_max_failures` (default 3) consecutive failed calls the breaker opens and calls to that upstream fast-fail with a new `circuit_open` error category naming the upstream and the time until the next probe; after `circuit_reset_seconds` (default 60) the next call probes and its outcome commits the state. Cached responses keep serving while the breaker is open (the fast-fail sits after the cache fast-path), other upstreams are unaffected, and `stm_proxy_health` renders a per-upstream `circuit breaker:` line from the same pure-read state labels as the surfacing breaker line. `circuit_open` rows count as upstream-attributable in the tool-exposure health filter so fast-fails don't dilute per-tool error rates during an outage. New per-upstream config `circuit_max_failures` / `circuit_reset_seconds` (`0` disables; connect-time snapshot like `max_retries`). **Behavior change**: after 3 consecutive failed calls an upstream's tools fail fast with `circuit_open` for up to 60s instead of each call burning the full retry/deadline budget; set `circuit_max_failures: 0` on an upstream to restore the old always-retry behavior.
- **`mms config validate`, unknown-key warnings, and visible parse failures** (#625, issue #611) — the proxy config models keep pydantic's default `extra="ignore"` (so an older binary tolerates fields a newer CLI wrote), which means a typo'd key silently vanishes across the 100+-field surface, and `load_from_file` collapsed "file present but broken" into the same `None` as "file missing" behind only a stderr warning — invisible for an MCP-launched stdio server whose stderr the client captures or drops. Three additions close the gap: (1) an annotation-driven `find_unknown_keys` walker names every dropped key as a dotted path (descending into `dict[str, Model]` fields like `upstream_servers` / `tool_overrides` but never into free-form dict leaves — `env`, `headers`, `server_name_map`, `origin.original` — classified off `model_fields` annotations, not a name allowlist, so it tracks model evolution), and unknown keys found in the raw file dict (before the env merge, so env-injected keys are never misattributed) are logged as one aggregated warning per load; (2) `load_from_file_with_status` returns `ConfigLoadResult(config, error, unknown_keys)` with `error` set iff the file exists but failed to parse — `load_from_file` delegates with unchanged signature/behavior — and `stm_proxy_health` now surfaces a parse failure as its cause instead of only the downstream "No upstream servers configured." symptom; (3) a new `mms config validate` command reports both the parse status and the unknown-key list for a config without starting the server.
- **Opt-in rotating file log under `~/.memtomem/`** (#626, issue #612) — the MCP stdio server logged to stderr only, which the launching client captures or drops, so diagnosing "why did my proxy do nothing" (the dark-failure modes in #611 are only visible there) meant hunting per-client log locations. A new `logging_setup.py` adds `PrivateRotatingFileHandler` (`0o600` file via `os.open`+`fchmod`, parent `0o700`, 2 MiB × 3 backups) wired through `configure_server_logging` (stderr always on; opt-in file via `MEMTOMEM_STM_LOG_FILE`, degrading to stderr-only on `OSError`); `server.main()` now folds `log_level` + `log_file` into one `STMConfig()` env surface, so a bad `MEMTOMEM_STM_*` value fails loudly at startup with a logged `ValidationError` instead of the lifespan raising it later unlogged, and `mms health` prints the active log destination (text + `logging` JSON key). The daemon's own `stm-daemon.log` converges onto the same hardened handler (see Upgrade notes). Redaction is untouched — it happens at message-construction time (`manager.py:_redacted_error`), so the file handler inherits it for free.
- **Startup warning when an LLM path runs with the privacy scan disabled** (#640, issue #610) — with `privacy_scan_enabled=false`, `ProxyManager` passes `None` for `privacy_patterns`, so raw upstream responses reach the external LLM provider without the #289 credential redaction; the scan is default-on, but an operator who flipped it off got no signal anywhere that credentials now leave the machine unscanned. Mirroring the #288 "config enabled but inert" startup warnings, `ProxyManager.start()` now scans the resolved compression and extraction paths and logs a WARNING naming each enabled site and the destination provider/endpoint when the scan is off. Scoped to *external* destinations via a new `LLMCompressorConfig.is_external_destination()` — OpenAI/Anthropic always qualify, Ollama only on a non-loopback `base_url` — so the common local-Ollama scan-off setup (text never leaves the box) stays silent; extraction's warning is further gated on `index_engine is not None` (the bundled `mms` server wires none, #288), and only an explicit `compression: llm_summary` is flagged, not `auto` (which resolves at runtime and would produce static false positives). Part 1 of #610; the entropy heuristic (part 2) is out of scope.

### Changed

- **`mms status` is a config summary; per-server detail moved to `mms list`** (#645, issue #614) — the two commands printed near-identical output (both enumerated every server's prefix/transport/compression/command), so neither had a clear job. `status` now answers "is the proxy set up and pointed at the right config": path, enabled flag, schema-validation warning, and `Servers: N (P host-pruned)` — the pruned count reuses `_origin_fully_pruned`, the same predicate behind `list`'s `*` marker and `remove`'s orphaning hint, so the three surfaces cannot disagree — plus pointer lines at `mms list` / `mms health` (or an `mms add` hint when empty). `list` stays the per-server view and gains a SURFACING column (the visible home of the per-server `mms surfacing` toggle, since status no longer shows it); deliberately no MAX_CHARS column — the effective value is per-tool once `mms tune --apply` writes `tool_overrides`, so read it via `--json` or the config file. **Behavior change**: `mms status` human output no longer prints per-server rows — scripts scraping its `compression=` / `surfacing=` lines must switch to `mms list` or `status --json`; `status --json` itself is unchanged apart from two additive keys (`server_count`, `pruned_count`), keeping the full redacted `servers` map that scripted consumers and the #476/GHSA redaction pins depend on.
- **mypy is now a required CI gate on both platforms** (#638, issue #617) — typecheck had been advisory (`continue-on-error: true` on the mypy step) since the Windows matrix landed, which let real errors accumulate unseen. The #617 burn-down fixed all 9 baseline errors and re-enabled the globally-disabled `attr-defined` error code (#635, 19 more errors fixed — including typing the pending-store params with the existing `PendingStore` Protocol and a `FeedbackDbStatus` TypedDict for `inspect_feedback_db`); this change then fixes the 9 remaining **Windows-only** errors the advisory step had been masking (POSIX-only stdlib usage — `fcntl` in `mms/state.py`, `os.getpgid`/`os.killpg`/`signal.SIGKILL` in `daemon/server.py` — now behind `sys.platform` guards mypy can narrow; all three sites were already runtime-unreachable on Windows, so the guards are runtime-equivalent) and drops the `continue-on-error` flag, so `typecheck (ubuntu-latest)` / `typecheck (windows-latest)` fail red on any new mypy error. The two typecheck contexts are added to branch protection's required checks alongside lint/test. CLAUDE.md, README, and CONTRIBUTING updated to match (`mypy` moves from "advisory" to must-pass). The `audit` job's pip-audit step is now the only advisory step in CI, on the same promote-when-baseline-clean trajectory (#609).

### Fixed

- **Tuner feedback no longer pools across servers sharing a tool name** (#643) — `get_tool_feedback_summary` aggregated compression-feedback rows with `GROUP BY tool, kind`, dropping the `server` column that `record()` persists, and the tuner joined feedback onto profiles by raw tool name — so with two upstreams exposing the same tool name, one server's feedback reports surfaced on the other server's profile and the feedback heuristic recommended tuning the wrong server's `tool_overrides`. Display-only wrong attribution in `stm_tuning_recommendations` so far; caught by review of the `mms tune --apply` PR (#642), which would have turned it into an automatic wrong config write. The aggregate is now keyed by `(server, tool)` — the identity every other per-tool store uses — and the tuner joins on the pair; the summary's only consumer is the tuner, so the shape change has a single call site.
- **A slow embedding endpoint no longer stalls the whole proxy** (#628, issue #618) — `EmbeddingScorer` makes a synchronous httpx call inside `score_sections` while every consumer runs on the asyncio event loop, so with an embedding relevance scorer configured (opt-in; the default BM25 scorer is pure CPU) one slow or unresponsive Ollama/OpenAI endpoint froze every concurrent proxied call, surfacing pass, and health probe for up to `embedding_timeout` (default 10s) per compression — measured end-to-end, a concurrent 1-line tool call took ~3.5s behind a 4s embedding block. Scorers now declare `uses_blocking_io` (read via `getattr` with a `False` default, so custom scorers keep the inline path), and a new `ProxyManager._compress_maybe_offthread` helper routes all eight scorer-carrying sync `compress()` sites through `asyncio.to_thread` only when the flag is set; `fallback_count` increments under a lock so worker-thread failures can't lose a count against the loop-thread metrics read. **Behavior change**: with an embedding scorer configured, compression runs on a worker thread (the loop stays responsive; per-call wall time and the BM25-fallback-on-error semantics are unchanged); the default BM25 path takes no thread hop and is byte-identical. Follow-ups deliberately out of scope: embedding response cache, circuit breaker on the embedding path, full async conversion of `compress()`.
- **The mid-loop reconnect-failure log no longer leaks the credentialed upstream URL** (#623, issue #622) — the #605/#606 credential-redaction sweep scrubbed every reconnect/cleanup log site in `ProxyManager` except one: the mid-loop reconnect failure on `_fetch_upstream`'s retry-continue path logged the raw exception at `logger.error`. `_reconnect_server` re-raises the underlying connect error, and for an HTTP/SSE upstream that httpx error embeds `cfg.url` — which can carry userinfo credentials — so a reconnect failure during a retry storm wrote the token to the logs, at the default ERROR level (broader than the DEBUG siblings). The site now renders through the existing `_redacted_error` choke point (`redact_url_userinfo` + `MAX_ERROR_MESSAGE_CHARS` cap), matching the three sibling reconnect-failure sites in the same loop. Pure hardening — no behavior change beyond the log string; a per-site redaction regression test now covers the mid-loop path the original sweep missed.

## [0.1.31] — 2026-07-03

### Added

- **`stm_surfacing_stats` warns on a zero-variance score distribution** (#573, issue #560 step 3) — the flat-score state (every recorded surfacing score identical for weeks) was only discoverable by querying `stm_feedback.db` by hand; the stats tool reported the degenerate scores without flagging that they carry no ranking information, even though in that state the `min_score` filter is a step function at the single observed value and the auto-tuner walks a gradient that doesn't exist. `FeedbackStore.get_stats()` now returns a `score_distribution` aggregate (`count` / `min` / `max`), computed in the same pass — and against the same `tool=` / `since=` filter — as the per-tool breakdown, so the warning always describes exactly the window being rendered (`min == max` is the zero-variance predicate; booleans are excluded so a corrupt JSON `true` can't masquerade as score 1.0). The tool renders a `WARNING: zero score variance` line when 10+ recorded scores are all identical; below that, identical scores are expected small-sample noise. Zero-traffic output is byte-for-byte unchanged, and stats dicts without the new key degrade to silence. This is the regression tripwire for the #572 root-cause fix below: whatever the next cause of a degenerate score channel is, the stats output itself now says so.

### Fixed

- **Circuit-breaker `is_open` / `state` / `time_until_reset` are pure reads** (#602, issue #600) — the open→half-open transition was performed as a side effect of the property read, and `stm_proxy_health` renders the surfacing breaker by reading `is_open` — so once the breaker was open and `reset_timeout` had elapsed, *running a health check flipped the breaker to half-open and then reported `closed (healthy)`*: a read that both mutated and misreported the state it claimed to observe. A new `_effective_state()` helper computes the effective state (open past its reset window → half-open) without assigning `self._state`; state is now committed only by `record_success` / `record_failure`, which recompute the effective state so a probe failing within the elapsed window re-opens the breaker exactly as before — driven by the outcome instead of by a prior read. Single-probe half-open enforcement (never actually enforced) stays out of scope and the docstring is corrected to stop overclaiming it. **Behavior change**: none external — `is_open` returns the same values and the gate/probe lifecycle is preserved; reading `is_open` / `state` / `time_until_reset` no longer mutates the breaker, so `stm_proxy_health` reports the true state, and `time_until_reset` returns `None` at/after the reset window rather than `~0.0`.
- **`_reconnect_server` is serialized so a reconnect race can't orphan an `AsyncExitStack`** (#599, issue #586) — the reconnect path is called from four unserialized retry-loop sites; two concurrent calls for the same dead upstream could interleave across the transport-spawn / initialize / list_tools awaits, so the loser's freshly-built `AsyncExitStack` (wrapping a live stdio child + fds) was assigned and then overwritten by the winner and *never closed* — a leaked child process + fds per race, repeating under a retry storm against a flapping upstream. A per-server `asyncio.Lock` plus a reconnect generation counter (captured before acquiring the lock; bumped only on a *successful* reconnect) now makes a caller that finds the generation advanced return without reconnecting — removing the orphaned-stack leak and collapsing N concurrent attempts into a single transport spawn. **Behavior change**: none user-visible; concurrent reconnects for one server serialize and deduplicate instead of racing.
- **`atomic_write_text` gains opt-in `fsync` durability for config/state files** (#598, issue #585) — the temp-in-same-dir + `os.replace` funnel for every config/state write is crash-correct but had no `fsync` before the rename (nor a directory fsync after), so under power loss / kernel panic the rename could become durable ahead of the data blocks, leaving a zero-length or partial `stm_proxy.json` after reboot — and `mms init` refuses to recreate an existing config, so recovery is manual. A new `durable: bool = False` parameter flushes + `os.fsync`es the temp fd before the rename and best-effort fsyncs the parent directory after (POSIX; a dir-fsync failure never fails a write that already landed). Opted in for the single-source-of-truth low-frequency writers (all five `cli/proxy.py` writers, host-config apply, the four `mms/state.py` savers); the hot-path per-fact markdown writers and the ephemeral daemon handshake stay non-durable. **Behavior change**: config/state/registry writes now fsync before returning (one disk flush each); `durable` defaults off so hot-path writers are unaffected, and an unclean shutdown can no longer truncate a config file to zero bytes.
- **The four unbounded telemetry tables are now age-bounded** (#597, issue #584) — `surfacing_events`, `surfacing_feedback`, `progressive_reads`, and `compression_feedback` had no `DELETE FROM` anywhere and grew forever (`cleanup_expired_queries` only *nulls* the query column, keeping the row); compounding this, the default no-`since` `stm_surfacing_stats` call does an unbounded `fetchall()` + per-row `json.loads` synchronously on the event loop, so after a long deployment each stats call became a multi-second stall blocking every proxied call in flight. A config-gated age window now bounds all four: `SurfacingConfig.stats_retention_days` (default 90) drives a new `delete_events_older_than()` wired into the engine's opportunistic cleanup tick (running before the query-null pass), and `retention_days` (default 90) on `ProgressiveReadsConfig` / `CompressionFeedbackConfig` drives a once-per-process startup purge mirroring `ProxyCache`'s. Bounding the table is also what fixes the `get_stats` stall. Set the relevant knob to `0` to keep the prior keep-forever behavior. **Behavior change**: rows older than 90 days are deleted (surfacing rows on the cleanup tick, the two proxy tables on next start); no change to the data served to callers.
- **`stm_proxy_select_chunks` / `stm_proxy_read_more` reach the SQLite pending store after a restart** (#596, issue #583) — the opt-in `pending_store: "sqlite"` backend exists so pending TOC/progressive entries survive restarts, but both retrieval endpoints failed to reach it because the compressor and progressive store are built lazily inside a *compress* call: `select_chunks` early-returned "Selective compression not active" when `_selective_compressor` was still `None`, and `read_more` called `_get_progressive_store()` with no `sel_cfg`, constructing a fresh `InMemoryPendingStore` that reported "not found or expired" while the row sat live on disk. A new `_fallback_selective_cfg()` scans the configured servers (server-level then tool overrides, deterministically) for the first that opts into SQLite and builds the configured store when nothing has been built yet — for `read_more` only when `_progressive_store is None`, so a live in-memory store still holding keys isn't clobbered. Both degrade to their existing sentinel strings (with a WARNING) on a SQLite open failure and pin no bad state. **Behavior change**: under `pending_store: "sqlite"`, the two retrieval endpoints now recover keys persisted before a restart instead of reporting "not active"/"not found"; no change for the default `memory` backend.
- **The `mms project` mutators are write-locked against lost updates** (#595, #604, issue #582) — every registry-domain CLI mutator runs under the cross-process write lock *except* `mms project`, which did not import `_write_lock` at all: its `init` / `enable` / `disable` / `list --prune` each did an unlocked read-modify-write of the shared `~/.mms/projects.toml`, so two concurrent runs (plausible with parallel agent sessions) both load the same base index and the loser's save silently drops the winner's row — no corruption, but a dropped project stops resolving by name until re-registered. `init` / `enable` / `disable` get the `@with_write_lock` decorator; `list --prune` wraps its load→prune→save span in `with state.write_lock(enabled=prune)` so a plain read-only `list` stays unlocked. The `WriteLockTimeout` attribution hint was also broadened to name the `mms project` mutators alongside the registry/sidecar commands that share the lock (#604, codex review of #595). **Behavior change**: concurrent `mms project init/enable/disable/list --prune` now serialize on the registry lock; a run that can't acquire it within the timeout fails with a clean attributed `Error:` (exit 1) instead of racing. No change to single-process usage or read-only `show` / `list`.
- **A detached daemon startup crash now logs its traceback** (#594, issue #581) — the detached child runs with `stderr=DEVNULL`, and `serve()`'s `try/except` guarded only `open_lock_fd`, so an exception in `_build_engine()` or `asyncio.start_server` propagated uncaught through `asyncio.run` to an interpreter traceback on the devnulled stderr — never through a logger — leaving `stm-daemon.log` empty while `mms daemon start` told the user to "check the daemon log". `run()`'s `asyncio.run(...)` is now wrapped in a top-level exception barrier mirroring the MCP server's #209 barrier: a clean anyio cancel-scope teardown logs at WARNING and returns 0, any other exception is `logger.exception`-ed (landing in `stm-daemon.log`) and re-raised so the exit code still reflects the failure. Pure observability — no behavior change on a healthy start.
- **Startup-failed upstreams are surfaced in `stm_proxy_health`** (#593, issue #580) — startup degrade for a failing upstream was already correct (`_connect_server` failure is caught, other upstreams proceed), but the degradation was *invisible from inside the session*: `self._connections` entries are created only on a successful connect and `get_upstream_health` iterates them only, so a startup-failed server did not appear in `stm_proxy_health` at all — the one `logger.exception` at startup was the sole trace. A new `self._failed_servers` map records the connect-error summary in the startup `except`; `get_upstream_health` merges these in as `connected: False` / `tools: 0` with an `error` field (a live connection wins over a stale failed entry, and a successful reconnect pops the record), and `stm_proxy_health` renders the previously-dead `DISCONNECTED` branch plus a `startup connect failed: <error>` line. The retry/re-registration half of #580 is deliberately left open (there is no plumbing to re-register an upstream's tools with FastMCP after startup). **Behavior change**: `stm_proxy_health` now lists configured-but-unconnected upstreams as `DISCONNECTED` with their startup error, where previously they were absent entirely; no change for healthy servers.
- **Timeout-retry is gated on tool idempotency so a slow write isn't replayed** (#592, issue #578) — the upstream retry loop retries on `asyncio.TimeoutError` by reconnecting and *re-invoking the same tool* up to `max_retries` times, but a per-attempt timeout only cancels our `asyncio.wait_for` — the upstream request may already have committed its side effect — so for a non-idempotent tool the proxy manufactured duplicate writes the client never asked for (up to 4 applications with `max_retries=3`), a semantic change relative to the client calling the upstream directly. A new `_tool_idempotent_for_retry` gate now decides whether a *timed-out* call may be re-invoked: only `asyncio.TimeoutError` is gated (connection-level failures stay retryable for every tool, since they overwhelmingly mean the request never completed); idempotency is `readOnlyHint is True and destructiveHint is not True` under both `strict` and `conservative` policies (a conservative *retry* verdict would re-execute an unknown tool's side effect, so unknown means don't replay); an explicit per-tool/server `cache: true` override or `tool_annotation_policy: ignore` keeps the old replay-on-timeout behavior. When the gate says no, the loop records the TIMEOUT metric, refreshes the connection, and re-raises the original `TimeoutError` without re-invoking. **Behavior change**: under the default `conservative` policy, a tool without `readOnlyHint: true` no longer has its call *retried* on a per-attempt timeout — the connection is still refreshed and the timeout propagates; transport-error retries are unchanged.
- **Surfacing timeouts now count toward the circuit breaker** (#590, issue #579) — a *hung* (not erroring) LTM timed out on every surfacing call, but `SurfacingEngine.surface()`'s `TimeoutError` branch recorded only the `error_timeout` observability outcome and never called `record_failure()`, so the breaker never opened: every surfacing-eligible proxied call paid the full `timeout_seconds` (default 3.0s), and because the timeout cancels the adapter mid-RPC (setting `_needs_reconnect`), each call also tore down and respawned the LTM stdio child — while `stm_proxy_health` kept reporting the breaker `closed (healthy)`. The timeout branch now records a breaker failure too; the distinct `error_timeout` outcome and the `stm_surfacing_stats` split are unchanged. **Behavior change**: after `circuit_max_failures` (default 3) consecutive timeouts the breaker opens and surfacing is skipped for `circuit_reset_seconds` (default 60s) instead of taxing every call, and the `stm_proxy_health` breaker line flips to `open (failing)`.
- **A SELECTIVE/HYBRID pending-store write fault degrades to truncation instead of discarding the response** (#589, issue #577) — the PROGRESSIVE branch and the ratio-guard fallback tiers already guard their store-touching calls (the in-code comment names the stake: an escape "DISCARDS an otherwise-successful upstream response"), but the SELECTIVE/HYBRID primary `_apply_compression` call was bare and `SQLitePendingStore` handles no `sqlite3.Error` anywhere. Under the opt-in `pending_store: "sqlite"` backend, a write fault — a writer holding the lock past the 3s busy timeout, disk-full, a corrupt DB — raised out of the pipeline, was recorded as INTERNAL_ERROR, and threw away the already-fetched successful upstream response. The call is now wrapped in `sqlite3.Error` (scoped to the store fault; a compressor logic error still propagates) and degrades to a boundary-aware truncation at the retention budget — the ratio ladder's terminal tier — labeled `selective→truncate_on_store_error` in metrics and excluded from the response cache, so a transient store failure can't pin the lossy truncation for the cache TTL and suppress the chunk-TOC protocol after the store recovers (the #496 lesson). **Behavior change**: such a fault now returns a truncated response (one WARNING, not cached) instead of failing the tool call; no change on a healthy store or the default `pending_store: "memory"` backend.
- **`ProxyCache.get()` degrades to a MISS on a SQLite fault** (#588, issue #576) — the response cache was best-effort on the write side only (`_store_cache` wraps `set()`; degraded responses skip the cache per #496), but the lookup SELECT ran unguarded and both `ProxyManager` call sites are bare, so a runtime `sqlite3.Error` mid-session — disk I/O error, page-level corruption, an external process holding the file past the busy timeout — failed the proxied tool call with INTERNAL_ERROR even though the upstream was healthy and the cache is only an optimization; a persistently broken cache DB took down every cache-eligible call until restart. `get()` now logs a WARNING and returns a MISS so the call falls through to the upstream — the same degrade pattern its own privacy-eviction guard and `GraphConsultCache.get()` already use. **Behavior change**: a broken cache DB now costs cache hits, not tool calls; no change on a healthy DB.
- **Metrics/cache store init failure degrades to disabled instead of preventing startup** (#587, issue #575) — `metrics_store.initialize()` and `proxy_cache.initialize()` were the only two store inits in the lifespan not wrapped in the degrade-to-disabled pattern their siblings use, so a corrupt DB file (first PRAGMA raises `file is not a database`) or a concurrent-migration race (two `mms` sessions both reading the pre-migration schema after a column-adding upgrade; the loser's `ALTER TABLE` raises `duplicate column name`) crashed `app_lifespan` — **the MCP server never started and every proxied tool went down because an optional telemetry/cache DB was unhealthy.** Both inits now log a WARNING and fall back to `None` (`TokenTracker(metrics_store=None)` / `ProxyManager(cache=None)` already tolerate the degraded state), and the metrics migration tolerates the lost-race `duplicate column name` per-column while re-raising any other `OperationalError`. **Behavior change**: on a corrupt/locked metrics or cache DB, `mms` now starts with that feature disabled (one WARNING per feature) instead of failing to start; no change on a healthy DB.
- **Surfacing requests the structured `mem_search` format by default, restoring real relevance scores** (#572, issue #560) — every surfacing event since 2026-06-08 recorded scores of exactly `0.03` (zero variance across queries, tools, and weeks), leaving `min_score` and the auto-tuner with no signal to act on. The upstream LTM scores were fine; the flatness was a rendering artifact of the compact default: core's compact formatter rounds scores to two decimals, RRF fusion scores live in `(0, ~0.033]` (k=60 → max `2/61 ≈ 0.0328`), so the whole distribution collapsed to `{0.02, 0.03}` and the `min_score` filter (default `0.03`) passed only the `0.03` bucket. Notably the `0.03` default was calibrated in #329 against a raw-float score sweep, so under compact rounding the deployed filter never operated in the regime that calibration assumed — and rounding happened *before* the filter, so true scores down to `~0.025` passed a floor they were actually below. `result_format` now defaults to `"structured"` (four-decimal scores — ~330 distinct values over the RRF range instead of two — and real chunk ids end to end, so per-memory `helpful` boosts reach the underlying chunk instead of silently no-oping); the client auto-downgrades to compact when the core doesn't advertise `"structured"` in `capabilities.search_formats`, so older cores are unaffected. The fake test server now honors `output_format` like real core in both formats (it advertised structured while only emitting compact — latent while the default was compact), always emits `chunk_id` like core's structured formatter, and renders compact scores with core's two-decimal rounding so compact-path coverage reproduces the #560 failure mode instead of hiding it (codex review round 1). **Behavior change**: recorded surfacing scores become varied four-decimal values instead of a constant `0.03`; effective selectivity tightens slightly (true scores in `[~0.025, 0.03)` no longer round up past the `0.03` floor) — the regime the #329 calibration chose; memories surfaced under the default carry real LTM chunk ids.
- **Cache hits reconcile with every number rendered next to them in `stm_proxy_stats`** (#570, issue #558) — the #536 counters left three exclusions that made the stats output irreconcilable: a cache hit never entered `total_calls` (an operator reading "Total calls: 100 / Cache hits: 40" could not match the numbers to 140 actual invocations), the cache's benefit was structurally invisible in the compression-savings figure it sits next to (hits re-run no compression), and a tool whose responses the cache can never store — mixed or non-text-only content, empty responses, progressive-passthrough degradations, transient retrieval keys — re-missed forever, growing `cache_misses` unbounded with a permanent 0% hit-rate contribution that pointed diagnostics at a tool the cache cannot help. Rather than folding hits into `total_calls` (the denominator of the per-stage latency averages and the unit of the per-tool char counters — a hit runs none of that pipeline) the summary now exposes the reconciliation explicitly: `total_invocations = total_calls + cache_hits + total_errors` (the three counters are mutually exclusive per call — every pre-`record()` stage failure raises, and the hit path swallows surfacing errors), rendered as `Total calls: N live [+ K failed] + M cache-served = T invocations`; hits carry their served chars (`cache_hit_chars`, the honest figure available without a cache-schema migration) onto the hits line; and a new `cache_unstorable` counter counts each store refusal of a *counted* miss, gated on the exact lookup-path conditions so force-forwarded calls that recorded no miss count nothing — rendered (only when non-zero) as an `Unstorable` line plus an effective hit rate over storable lookups, so a never-cacheable-heavy workload no longer reads as a depressed hit rate. The `Savings` and `Errors` lines are labeled with their denominators (`compression of live calls` / `% of live attempts`). Converged through four codex review rounds (2→1→1 Major, then SHIP). **Behavior change**: an empty upstream response now records a 0/0 metrics row (in-memory and `proxy_metrics.db`), mirroring the non-text branch — previously it recorded nothing (the R8 characterization pin from the A1 refactor, amended deliberately); `get_summary()` gains `total_invocations` / `cache_hit_chars` / `cache_unstorable` (no existing key changes meaning) and the `stm_proxy_stats` lines change shape as described.
- **Upstream tool annotations are refreshed on `tools/list_changed`, and cache rows the change made unsafe are invalidated** (#568, issue #557) — the cache-eligibility gate (#535) reads `readOnlyHint` / `destructiveHint` from the per-connection tool snapshot, which was populated only at connect/reconnect; nothing in the proxy consumed `notifications/tools/list_changed`, so an upstream that re-declared a tool from read-only to may-mutate at runtime kept its connect-time snapshot indefinitely and a second identical call was served the pre-flip cached success **without re-executing the now-mutating side effect** — the exact replay #535 closed, reopened by staleness, self-healing only on an error-driven reconnect. Both upstream `ClientSession` constructions now wire a message handler that reacts to the notification by scheduling a coalesced background refresh (one in-flight `list_tools` per server; a notification landing mid-refresh triggers exactly one more pass; a refresh racing a reconnect is dropped by a session-identity guard): the tool snapshot is reassigned and cache rows are deleted for any tool whose eligibility verdict flipped eligible→ineligible under the current config, plus tools that disappeared from the advertised list (their rows could only mask the removal). Deletion on top of the gate is deliberate — a pre-flip row would otherwise outlive the flip and could serve again once the annotations or overrides move the verdict back. Comparing *verdicts* rather than raw annotations means an operator's explicit per-tool `cache: true` override keeps suppressing invalidation. The refresh bookkeeping is reset in `stop()` and the double-start guard (a drain task cancelled before its first step never runs its `finally`, which would otherwise silently drop every later notification for that server on manager reuse — caught by codex cross-review). **Behavior change**: the proxy issues an extra upstream `tools/list` request per (coalesced) `list_changed` notification, previously dropped by the SDK's default handler; cache rows for tools that flip toward may-mutate or vanish are deleted at refresh time instead of surviving until TTL expiry; and the per-connection tool snapshot (hence the advertised set on the next `tools/list`) now tracks runtime list changes instead of staying frozen until reconnect. Upstreams that change annotations *without* emitting `list_changed` still heal on the next reconnect, as before.
- **`ttl<=0` now invalidates a stale cached row on every response shape that bypasses the text store path** (#548, #550, issue #541) — the store-side `ttl<=0` self-heal in `ProxyCache.set` only ran on the TEXT store path, so a row left behind by an earlier text response for a `(server, tool, args)` key was never invalidated once caching was disabled and the same key returned a response that never reaches that store: a non-text-only response (early-returns before the Stage-5 store), a mixed text+non-text response (skipped by `_store_cache`'s text-only gate), a text-bearing error (raises before the store), an empty response, or a text response that skips the store for any other reason (cache-ineligible tool, progressive-passthrough degradation, transient retrieval key). While `ttl<=0` the lookup is bypassed so the stale row is never *served* during the disabled window, but raising the TTL back within the row's frozen window (per-row TTL is frozen at write time) made the now-eligible lookup serve the stale text — most likely on the `cache_ttl_seconds: 0` headline case (disabling caching for a volatile/binary tool whose response shape flips text→non-text). The delete-by-key is now factored into `ProxyCache.invalidate`; `_store_cache` resolves the TTL once and, when it is `<=0`, invalidates and returns above the whole store-skip chain, while the non-text / error / empty early-return paths invalidate inline — so every non-self-healing path drops a stale row when the resolved TTL is `<=0`. This preserves #536's zero-I/O posture for the steady-state text / no-row disabled-cache path; the only added I/O is one `DELETE` per such call under a disabled cache, bounded to calls that actually occur.

### Security

- **Credential-bearing connection-lifecycle cleanup logs are redacted on the reconnect / double-start / stop paths** (#606, issue #605) — the deferred sibling of #593. #593 closed a credential-leak class on the *startup* connect path (httpx transport exceptions embed the credentialed request URL, and `logger.debug(..., exc_info=True)` re-emits it in the traceback tail) via the single choke point `ProxyManager._redacted_error(exc, url)`. The same treatment now covers the sibling cleanup logs that close or reopen `AsyncExitStack`s wrapping transports opened with the same credentialed `cfg.url` — the `start()` double-start guard's per-connection stack close, `stop()`'s "Failed to close connection stack", both `_reconnect_server` cleanup logs, and the three `_fetch_upstream` post-deadline / post-error reconnect messages (which also gain the previously-absent server name). Each now renders the exception via `_redacted_error(exc, url)` (URL userinfo scrubbed, then capped) and drops `exc_info=True`. Sites with no credentialed URL in the exception path (tool-graph / store / telemetry closes, the empty `self._stack.aclose()`) deliberately keep `exc_info` for non-credential debugging. **Behavior change**: these DEBUG logs lose the `exc_info` traceback (the leak vector) in exchange for the redacted exception text; every credential-free `exc_info` debug path is untouched.
- **Quoted-JSON credential labels are caught beyond the AWS spellings** (#565, issue #562) — #553 added quoted-key detection for the two AWS secret-material labels only; the identical gap remained for the rest of the label vocabulary. The generic label rules end in `\s*[:=]`, and a quoted JSON key's closing quote sits between the label and the colon, so `"password": "hunter2"`, `"api_key": "sk-…"`, camelCase `"accessToken": "ya29.…"`, and dict-repr `{'password': 'hunter2'}` matched **zero** patterns — and JSON-serialized credentials are high-frequency tool output (`docker inspect`, `kubectl get secret -o json`, DB connection configs, OAuth token responses). One general quoted-label rule reuses #553's FP-guard shape — quote directly on both sides of the label, value must open as a string — so JSON-Schema object values (`"access_token": {"type"…` — login/OAuth tool schemas carry these constantly), embedded labels (`"my_api_key_name": …`), and prefixed keys (`"tools.api_key": …`) never fire; the optional `[_-]?` separator lets camelCase keys match under `(?i)`. `pwd` is deliberately excluded from the quoted vocabulary — shell/file tools legitimately return `"pwd": "/home/user"` working-directory fields. **Behavior change**: responses carrying quoted credential labels now route away from external-LLM compression strategies and are excluded from the response cache, and tool metadata carrying them is withheld from `tools/list` under the strict exposure profile — the same fail-safe treatment the unquoted spellings already get.
- **The `x-amz-security-token` wire label is caught (header + presigned-URL query param)** (#564, issue #561) — #553 catches AWS secret material by config/JSON label, but the label AWS actually puts on the **wire** for the same session-token material was covered by no pattern: the `x-amz-security-token` request header (emitted verbatim in botocore DEBUG logs and HTTP-header dumps) and the presigned-URL `X-Amz-Security-Token=…` query parameter (present in every presigned S3 URL generated with temporary credentials). `session[_-]?token` cannot cross the `security-token` spelling and the kebab shape has no `aws` separator before the label, so detection relied on an `ASIA…` key ID co-occurring in the same text. One new rule mirroring #553's two-alternative shape: a quoted form (serialized header dicts; string-opening value, so OpenAPI/JSON-Schema header *definitions* with object values never fire) and an unquoted form (raw header line, presigned-URL query param) whose left boundary rejects only a directly preceding **separator** (`(?<![_.\-])`) — kebab/dotted compounds that merely name the header (`forward-x-amz-security-token: true` config knobs, `proxy.headers.x-amz-security-token` telemetry heads) stay negative, while bytes-repr wire dumps, which render the newline before the header line as a literal `\r\n` and so put an alphanumeric directly before the label (`send: b'…\r\nx-amz-security-token: FwoG…'` — `http.client` debuglevel), stay positive. The boundary class was adjudicated against a codex cross-review finding (full details in the #564 review comment). **Behavior change**: responses carrying this label now route away from external-LLM compression strategies and are excluded from the response cache, and tool metadata carrying it is withheld from `tools/list` under the strict exposure profile. *(Sync note: #564 + #565 move `CREDENTIAL_PATTERNS` 17 → 19; the LTM forward-sync carrying both rules is memtomem#1541, restoring byte-identical same-order equality at 19 — after which the #559 content-hash pin can land.)*
- **AWS secret material is caught by label (`SECRET_ACCESS_KEY` / `SESSION_TOKEN`)** (#553) — the credential scan caught AWS key **IDs** (`AKIA`/`ASIA` prefixes) but not the secret **material** those IDs unlock: `secret[_-]?key` needs its two words adjacent (`secret_access_key` splits them) and `access[_-]?token` needs the literal `access` (`session_token` has neither), so a tool response echoing an `env | grep AWS` block or an STS AssumeRole JSON scanned clean and could be routed to an external-LLM compressor or stored in the response cache. One new `CREDENTIAL_PATTERNS` rule with two alternatives: a **quoted-key form** (`"SessionToken": "…"` — STS JSON, python-dict repr, kebab-case serialized headers; the quote must sit directly on both sides of the label and the value must open as a string, so JSON-Schema properties (`"session_token": {"type"…`) and tool-name-keyed telemetry dicts (`"aws.get_session_token": …`) never fire) and an **unquoted label form** (`AWS_SECRET_ACCESS_KEY=`, `aws_session_token = ` — env output, `~/.aws/credentials` INI, TOML dotted keys, namespaced `TF_VAR_aws_secret_access_key=`) carrying a left boundary (token start or a directly preceding `aws` separator) so identifiers that merely *embed* the label — `get_session_token: unhealthy`, `supports_session_token: true`, `rotateSecretAccessKey: done` — don't mask benign tools or degrade routing. STM-origin: `CREDENTIAL_PATTERNS` moves to 17 while LTM's mirrored set stays at 16 until the forward-sync into memtomem LTM's `privacy.py` lands (the inverse of the `#1488`→`#1491` reverse-sync direction; a content-hash pin over the shared subset is tracked in #559). **Behavior change**: responses carrying these labels now route away from external-LLM compression strategies and are excluded from the response cache — the same fail-safe treatment every other credential label already gets — and tool metadata carrying them is withheld from `tools/list` under the strict exposure profile.
- **Compression-routing credential scan mirrors LTM's seven provider-token patterns** (#549) — STM's `CREDENTIAL_PATTERNS` (the compression-ROUTING signal that steers a credential-bearing payload away from external-LLM strategies) was blind to seven secret formats that memtomem LTM blocks at its write-rejection boundary: modern OpenAI keys (`sk-proj`/`svcacct`/`admin`, `T3BlbkFJ`-anchored), Anthropic (`sk-ant-NN-…AA`), the `gh[ousr]_` GitHub token family, Google `AIza`, GitLab `glpat-`, Hugging Face `hf_`, and PyPI macaroons. A response carrying one of these could be routed to an external-LLM compressor here even though LTM refuses to store it. The seven are now mirrored back (reverse sync) so STM's `CREDENTIAL_PATTERNS` equals LTM's `DEFAULT_PATTERNS` exactly (16 secret-class patterns); the regex strings are byte-identical and case-sensitive on the fixed-case provider prefixes (`sk-`, `AIza`, `glpat-`, `hf_`, `gh*_`) to keep `re.search` linear-time and the false-positive profile tight. PII (email) is deliberately NOT crossed over — it stays in STM's storage-gating `PII_PATTERNS` only — per the asymmetric-sync rule now spelled out in the `privacy.py` module docstring. The source issues `#1488` (LTM-side origin) / `#1491` (reverse-sync tracking) refer to the memtomem LTM repo (`github.com/memtomem/memtomem`), not this one. No proxy runtime or config surface changes. *(Set-equality note: #553 above adds a 17th, STM-origin pattern, so the byte-identical-equality claim holds for the 16 mirrored patterns only until the LTM forward-sync restores full equality — integrity of the shared subset is tracked by the #559 content-hash pin.)*

## [0.1.30] — 2026-06-30

A security-hardening release. Three coordinated fixes close an ungated
project-local config adoption path during import / host-sync, `env` / `headers`
leakage in `--json` output, and a non-loopback bind of the surfacing daemon.
Each ships behind an explicit opt-in so an existing trusted workflow can
re-permit the prior behavior, and none changes the proxy runtime.

These fixes were developed and merged through GitHub's private security-fork
flow, so they carry no public PR number; citations below are the GitHub
Security Advisory IDs (`GHSA-…`).

### Security

- **Project-local MCP configs are gated before registry adoption during import / host-sync** (GHSA-9hjq-vxq2-36px) — `mms import --apply` and `mms host sync --apply` fed `discover("all", cwd)` into the global registry, which reads project-local config files under the current directory (`<cwd>/.mcp.json`, `<cwd>/.cursor/mcp.json`). An untrusted repository checkout can ship those files, so adopting them without acknowledgement let a checkout register a command that later runs with the user's privileges — and `mms host sync`'s confirmation gate covered only the REMOVE/RESTAMP buckets, leaving ADD entirely ungated. A new `is_repo_local` marker on `ImportCandidate` is set only at the two scanner sites that read a file under cwd; both registry-writing buckets now fail closed before any write when they adopt a repo-local candidate — ADD (`new`) in both commands, and (under `--force`) RESTAMP in `mms host sync` — unless the new `--allow-project-configs` flag is passed. The marker keys on the source *file location*, not the source label: `Claude Code (project)` entries live in the user's home `~/.claude.json` and a repo checkout cannot ship them, so they stay ungated; sidecar BACKFILL stays ungated (it records a drift hash, not a registry command); `mms init` / `mms add --from-clients` are unaffected (explicit selection flow). **Behavior change**: `mms import --apply` / `mms host sync --apply` now abort before writing when a candidate originates from a project-local file, unless `--allow-project-configs` is passed.
- **`mms status --json` / `mms list --json` mask `env` and `headers` values** (GHSA-fpm7-rf53-vjc9) — `_redacted_servers_json` stripped the imported `origin.original` block (#476) but passed each server entry's own active `env` and `headers` straight through to `--json`. That machine-readable output is routinely piped to scripts, CI logs, issue comments, and agent transcripts, so a token stored in `env` / `headers` could leak verbatim. Every `env` / `headers` value is now masked (keys preserved) so the JSON surface is log-safe; all values are redacted rather than only classifier-flagged ones, to catch `Cookie`-style headers and short/punctuated secrets a key/value heuristic would miss. Because `--json` reads the raw config (not a validated `UpstreamServerConfig`), a hand-edited / corrupted non-dict `env` / `headers` is replaced wholesale with the sentinel rather than emitted verbatim. Redaction is output-only — the function returns shallow copies and the on-disk config is unchanged. **Behavior change**: `--json` no longer emits `env` / `headers` values (the keys remain).
- **Surfacing daemon rejects a non-loopback `host` bind** (GHSA-wf6f-mgj9-wf8r) — `DaemonConfig.host` had no validation, so `MEMTOMEM_STM_DAEMON__HOST=0.0.0.0` (or an empty string, which `asyncio.start_server` treats as all-interfaces) would bind the surfacing daemon to a non-loopback interface with no pushback. The daemon is local-only and authenticated by a per-start random token, not network ACLs, so a non-loopback bind widens the attack surface from local processes to network-adjacent clients. A model validator now rejects a non-loopback `host` unless the new `daemon.allow_non_loopback=true` opt-in is set; loopback is detected via `ipaddress.ip_address(host).is_loopback` plus a literal accept for the hostname `localhost`, so the whole `127.0.0.0/8` range and IPv6 `::1` forms stay valid while `host=""` and `0.0.0.0` are treated as non-loopback. `SECURITY.md` is updated accordingly. **Behavior change**: a config setting `daemon.host` to a non-loopback address now fails at load unless `daemon.allow_non_loopback=true`.

## [0.1.29] — 2026-06-24

An import-reversibility and external tool-graph eligibility release. The `mms eject` round-trip makes STM's upstream import reversible: imported upstreams now capture their host-config provenance at import time (and redact it from `--json`), every prune is appended to an append-only backup log before the host original is deleted, all `stm_proxy.json` mutators serialize under a single cross-process write lock, and the new `mms eject` command restores an imported server's verbatim entry to its host MCP client config — verifying the restore before it removes the STM entry — with `mms list` / `mms remove` surfacing the new provenance. A second, opt-in feature wires an optional external tool-graph eligibility provider into the exposure path: cross-server authorization/data-flow facts can withhold tools at `tools/list` time and sink eligible-but-risky tools in the ranking telemetry, with the once-per-start consult disk-cached behind a live-`graph_generation` probe that never masks a degraded graph. Two observability additions round it out — `stm_selection_stats` surfaces the selection-telemetry log and `stm_progressive_stats` now reports primary-store degradation — alongside fixes that surface escaped background-task exceptions and degrade a failed primary progressive store to an uncached passthrough. This release also completes Track B's multi-host hook support: `mms hook install` / `uninstall` register STM's PostToolUse hook into each host's own config (Claude / Codex / Cursor / Kimi) and `mms hook --host` routes the runtime payload through the matching per-host adapter, so memory surfacing reaches Codex CLI, Cursor, and Kimi Code — surfacing-only, since native output replacement ports to no non-Claude host. Supporting changes move the hook↔daemon wire onto a canonical tool vocabulary at protocol v2 and add `mms daemon stop --all` to reap daemons orphaned under a stale fingerprint.

Citations are the merged PR numbers; an `issue #N` reference is added for source-issue traceability where one exists.

### Added

- **`mms hook install` / `uninstall` — per-host PostToolUse hook registration** (#525) — new `mms hook install --host <claude|codex|cursor|kimi>` writes STM's PostToolUse hook block into the host's own config so the host fires `mms hook --host <name>` after each built-in tool call: `~/.claude/settings.json` + `~/.cursor/hooks.json` (JSON), `~/.kimi/config.toml` + `~/.codex/config.toml` (TOML, via the existing `tomli-w` dep; Codex's nested `[[hooks.PostToolUse]]` schema pinned to the official `developers.openai.com/codex` sample). The tool matcher is derived from each adapter's `native_tool_map` ∩ the read-like surface allowlist (Claude `Read|Grep|Glob|Bash`, Kimi `Shell|ReadFile`, Codex `^Bash$`; Cursor's post-tool hook is matcher-less), so a registered matcher can never advertise a tool the live hook ignores. The merge is **idempotent** — an existing STM block, recognized by command shape (global `memtomem-stm hook …` or `uv run … memtomem-stm hook …`, any `--host`/entry point), is updated in place, never duplicated — and `uninstall` is **symmetric**: it removes exactly what install adds, prunes the emptied containers, and leaves hand-written hooks untouched. Both default to a **dry-run preview**; `--apply` writes after backing up any prior file to `<path>.bak`, and a config that exists but does not parse is refused (never clobbered). **TOML hosts are re-serialized**, so comments/formatting in `config.toml` are not preserved — the preview states this and the `.bak` is the safety net (JSON has no comments). The `mms hook` command becomes a group: bare `mms hook [--host …]` is unchanged (the runtime PostToolUse bridge — it still reads stdin and exits 0), with `install`/`uninstall` as subcommands. Surfacing-only on every host (B0: native output *replacement* ports to no non-Claude host); post-install notes flag each host's runtime caveat (Codex's `/hooks` trust step; Cursor's documented-but-runtime-no-op `additional_context`; Kimi's unverified exit-0 stdout inject).
- **`mms hook --host <name>` selects the per-host adapter; non-Claude surfacing goes live** (#524) — wires the dormant Codex/Cursor/Kimi adapters (#520/#522/#523) into the live `mms hook` path: `--host` (`claude`/`codex`/`cursor`/`kimi`) routes the PostToolUse payload through the matching adapter's parse → render → serialize chain, so STM's memory surfacing now reaches Codex CLI, Cursor, and Kimi Code — not only Claude Code. Surfacing-only on the non-Claude hosts (B0: native output *replacement*/compression ports to no other host); Kimi receives the surfaced block as raw stdout (no JSON envelope), Codex/Cursor as their respective JSON shapes. `--host` defaults to `auto`, which infers the host from the payload shape (`detect_host`) and falls back to Claude — so the original `mms hook` Claude registration keeps working unchanged. **Auto-detect cannot distinguish Codex from Claude** (their payloads are byte-identical) and cannot identify Kimi from a malformed payload, so per-host registration should pass an explicit `--host`. The hook still always exits 0 and passes the tool output through on any problem (an unrecognized runtime `--host` now falls back to auto-detect rather than erroring — see #526).
- **`mms daemon stop --all` + `status` orphan reporting** (#518, issue #517) — daemons left under a stale config fingerprint are now visible and reapable. A fingerprint changes on any fingerprinted config field or a `PROTOCOL_VERSION` bump (folded into the fingerprint since #516, so every upgrade across one counts); the old daemon then lives under the *old* fingerprint, where `mms daemon stop`/`status` (keyed to the *current* fingerprint) never look. `mms daemon status` now reports any live daemon under a different fingerprint (a text warning + a `foreign` array in `--json`, never the auth token); `mms daemon stop --all` SIGTERMs them. This matters most for a daemon pinned with `daemon.idle_timeout_seconds=0`, which never idle-shuts-down and previously had to be killed by hand. **Behavior change**: the default `mms daemon stop` scope is unchanged (current config only) and `restart` is unaffected; `--all` is opt-in because a live daemon under another config may be intentional. Foreign daemons are identified by recorded pid (a protocol-mismatched daemon can't be pinged), so a crash-orphaned handshake naming a recycled pid is a documented residual risk — the same one the pre-existing same-config SIGTERM fallback carries. POSIX-only: Windows has no reliable signal-0 liveness check, so foreign detection is disabled there (current-config behavior unchanged) until the cross-platform connect-probe in #519 lands.
- **Import provenance captured at import time** (#476, issue #475) — `mms init` and `mms add --import` now record an `origin` block on each imported `UpstreamServerConfig` (`schema_version`, per-source `kind`/`pruned`, `imported_at`, and the verbatim host entry under `original`). This is the data foundation for the new `mms eject` round-trip. **Behavior change**: `mms status --json` / `mms list --json` no longer dump the raw `original` host entry (which could leak `env`/`headers`); the serializer keeps the provenance summary and replaces `original` with a `has_origin` marker. The proxy runtime never reads the block; older binaries ignore it via pydantic `extra="ignore"`.
- **Backup-before-delete log and per-source pruned status for prune; cross-process config write lock** (#477, issue #475) — every prune path (`mms add --import --prune`, `mms init --prune-originals`, standalone `mms prune`) now appends the verbatim host entry to `~/.memtomem/pruned_upstreams.json` (`0600`, append-only) *before* deleting the host original; a failed append fails that source's prune and skips the delete. Successful prunes flip the matching `origin.source`/`origin.duplicates` row to `pruned: true` + `pruned_at`. **Behavior change**: all `stm_proxy.json` mutators (`add`, `init`, `remove`, `surfacing`, `prune`) now run under one `~/.memtomem/.stm_proxy.lock` cross-process write lock, so a concurrent mutator can no longer resurrect a removed entry by saving over a stale load.
- **`mms eject` — restore imported upstreams to their host config** (#478, issue #475) — new `mms eject NAME... [--to|--keep|--force|--allow-argv-secrets|--accept-schema-loss|--dry-run|--yes]` command restores an imported upstream's verbatim `origin.original` payload (captured in #476) back to its host MCP client config, verifies the restore by re-reading the backing host file, and only then removes the STM entry. This is the third opt-in writer to the otherwise read-only source-client contract. Writes via `claude mcp add-json` (Claude Code user/local) or atomic JSON edit (`.mcp.json` / Claude Desktop); a post-write verify mismatch keeps the STM entry by default (`--accept-schema-loss` opts out), secret-valued env/headers gate the argv shell-out (TTY confirm / `--allow-argv-secrets`, never bypassed by `--yes`), and any `add-json` failure is non-fatal per entry. STM entry removal runs under the #477 write lock; `--dry-run` skips it.
- **`mms remove` orphaning hint and `mms list` ORIGIN column** (#479, issue #475) — `mms remove` now prints an advisory note before its confirm prompt when the recorded provenance shows removal would leave the server registered nowhere (primary source pruned, no surviving un-pruned duplicate), pointing the operator at `mms eject NAME`; the removal is never blocked. `mms list` gains an `ORIGIN` column showing `origin.source.kind` with a `*` marking a pruned host original (legend rendered only when a starred row exists). `--json` output is unchanged. Reference docs for the whole import round-trip (`docs/cli.md` eject section, README reversibility note) land here.
- **Optional external tool-graph eligibility provider — config + adapter** (#491, issue #465) — new default-off `ToolgraphConfig` on `ProxyConfig.toolgraph` (stdio launch `command`/`args`/`env`, `agent_id`, `server_name_map`, `query_profile`, the four `on_*` failure knobs, `risk_penalty_scale`, `timeout_seconds`) plus a connectable `ToolgraphConsultAdapter` that consults an external authorization/data-flow graph over MCP for cross-server eligibility facts. The graph is consulted, never proxied, and STM holds no Python-level dependency on it. `on_unreachable`/`on_tool_not_found` default `open` (enhancement, not a hard dependency); `on_agent_not_found`/`on_protocol_error` default `fail_start`. Nothing is wired into the exposure filter in this PR; an enabled-but-inert block logs a startup WARNING.
- **Tool-graph eligibility provider wired into the exposure hard filter** (#492, issue #465) — when `toolgraph.enabled`, `ProxyManager` consults the provider once at startup and feeds its verdict into the `tools/list` exposure filter, replacing the inert warning from #491. Per-candidate rejects ride the profile-gated signal block under `toolgraph_*` reject codes (ranked above `unhealthy`, below `sensitive_metadata`; an unrecognized reason falls back to a fail-safe `toolgraph_rejected` — still withheld); a `closed` whole-call knob can withhold every tool. **Behavior change**: with the block enabled, tools the graph rejects are removed from the advertised set. A misconfigured provider resolving to `fail_start` raises out of `start()` before any tool is advertised; any failure resolving to `open` skips the external rules for the session and is surfaced loudly (startup WARNING + a `DEGRADED` line in `stm_proxy_health`). The consult populates the `graph_generation` field in the selection telemetry log.
- **Tool-graph `risk_score` consumed as relevance `risk_penalty`** (#495, issue #493) — the external graph's soft per-candidate `risk_score` (`[0,1]`, carried on eligible candidates via a second `rank_features` startup consult) is mapped onto the tool-relevance ranker's `risk_penalty` (`penalty = min(risk_score * risk_penalty_scale, 1.0)`), composed with the native review penalty via a complement-product, so eligible-but-risky tools sink in the ranking telemetry — never in exposure. A new `risk_penalty_source` (`none`/`review`/`graph`/`review+graph`) rides every ranked record, graph-penalized calls stamp the `v3-bm25-graph-risk-penalty` ranker cohort, and `stm_proxy_health` surfaces the per-session count. Replaces the inert `0.0` placeholder behind `toolgraph.risk_penalty_scale`.
- **Tool-graph startup consult is disk-cached** (#500, issue #494) — when `toolgraph.enabled`, the once-per-start eligibility consult is cached in a new SQLite store (`~/.memtomem/toolgraph_consult.db`, new `consult_cache_enabled` default `True` + `consult_cache_path` on `ToolgraphConfig`), so a restart skips the expensive `eligible_tools(refs)` + `rank_features(refs)` graph evaluation when the graph state is unchanged. Every start still runs a cheap `eligible_tools([])` probe to read the live `graph_generation`, so the cache can never mask a degraded/unreachable graph (the `on_*` knobs and `DEGRADED` health line stay loud) and only an agent-found success is written. Raw ref-level facts are cached and re-mapped downstream every start, so `on_tool_not_found` / `risk_penalty_scale` changes take effect on a hit; a ref-set or `server_name_map` change invalidates via the candidate hash.
- **`stm_selection_stats` observability tool — read-side surface for selection telemetry** (#484, issue #467) — surfaces the JSONL selection/execution log (added in #471) through a new opt-in observability MCP tool: live write-path counters plus a persisted aggregate (event counts, selections by ranker version, by server and tool, execution ok/error rate and latency p50/p95/p99, and the hard-filter reject-reason tally from #465). Makes accumulated telemetry inspectable ahead of offline replay/eval (#468). Advertised only when `MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true`; reads the active log file (rotated backups are noted but not parsed).
- **`stm_progressive_stats` surfaces primary-store degradation** (#499) — adds a `Primary-store degradation (last 24h)` section reporting the count of `progressive→passthrough_on_error` events (the degradation introduced by #496) plus the top affected server/tool pairs, via a new `MetricsStore.get_progressive_degradations()`. Read from the metrics store independently of the reads tracker and shown even when reads tracking is disabled, so a failing backing store cannot go silent. Honors the existing `tool` filter.

### Changed

- **Runtime `mms hook --host <invalid>` now fails open instead of exiting 2** (#526, reversing #524) — the runtime PostToolUse bridge is fired *non-interactively by the host*, and every supported host treats a non-zero hook exit as a block/deny/correction (Claude exit 2 → stderr-to-model block; Cursor → permission deny; Kimi → stderr→LLM correction; Antigravity → deny). #524 made an unrecognized `--host` a `click.Choice` usage error (exit 2), which is correct at an operator's terminal but, on the runtime path, surfaces to the host as a blocked tool call — violating the always-exit-0 fail-open contract. The runtime `--host` is now a plain string with an **optional value** (`is_flag=False` + `flag_value="auto"`) validated in the command body: `auto` → `detect_host`, a known host → that adapter, an **unknown** value → log a warning and fall back to auto-detect (`detect_host`, which defaults to Claude). This closes *both* `--host` argv shapes that previously exited 2 before the body ran — an unrecognized value (`--host bogus`) and a bare `--host` with the value omitted — into the fail-open path, so no runtime `--host` ever yields a non-zero exit. The `install` / `uninstall` subcommands keep the strict `click.Choice(known_hosts())` and a required value — those are operator commands where an exit-2 usage error on a typo is the right feedback. Reachable only via a hand-edited host config or a future STM version renaming a host while an old registration still names it; both now degrade to a safe pass-through.
- **`mms hook` gates on a canonical tool vocabulary** (#515) — the built-in-tool surfacing/compression bridge no longer hard-codes Claude Code's PascalCase names. Each host adapter maps its native PostToolUse tool names into STM's canonical vocabulary `{read,grep,glob,shell,web_fetch,write,edit}`, and the surface allowlist (`read,grep,glob,shell`) + the shell-only compression gate key on the canonical name, so one set of gates works across hosts (groundwork for the Cursor/Kimi/Codex adapters). `mcp__`-prefixed tools are skipped (already proxied). Claude surfacing behavior is unchanged: the surfacing engine still sees the host-native tool name for query extraction. **Behavior change**: `MEMTOMEM_STM_HOOK_SURFACE_TOOLS` now documents *canonical* names (`read,grep,glob,shell`); it stays back-compatible — a legacy native value (`Read,Grep,Glob,Bash`) still resolves — and an unrecognized token is now logged and dropped instead of silently building an allowlist that matches nothing.
- **Hook↔daemon wire carries the canonical call; daemon protocol → v2** (#516) — the `mms hook` daemon link now transports a serialized `CanonicalHookCall` (`to_wire`/`from_wire`) instead of the host's raw PostToolUse payload, so the warm daemon needs no host knowledge (the per-host adapters plug in client-side). The `tool_response` object is no longer sent (compression runs in the hook process; the daemon reads only the flattened text). `PROTOCOL_VERSION` bumps 1 → 2 and is folded into the daemon's `config_fingerprint`, with an explicit per-frame version check on both ends. **Behavior change**: upgrading STM while a daemon is running no longer reuses the old daemon — it is wire-incompatible at a different fingerprint, so a fresh v2 daemon is auto-spawned on the next hook call (a brief transient double-daemon). Under the default idle timeout the old daemon shuts itself down shortly after; if you pinned it with `daemon.idle_timeout_seconds=0` it stays up and — being at the old fingerprint — is invisible to `mms daemon stop`/`status`; stop it with `mms daemon stop --all` (#518).
- **Selection-telemetry `execution.cache_hit` is now populated** (#485, issue #467) — the reserved field is set `true`/`false` per call (served from the proxy response cache vs a live upstream call; `null` when a raise escaped before it was attributable), and `stm_selection_stats` reports the cache hit/miss rate. **Behavior change**: when `selection_telemetry.enabled`, execution records now carry a real `cache_hit` value instead of `null` — additive, the schema key set is unchanged.

### Fixed

- **`mms hook install` / `uninstall` robustness — sibling clobber, command false-positive, single-slot `.bak`** (#530, issue #529, all in the unreleased #525 code) — three pre-existing gaps in the per-host hook-registration read-modify-write, surfaced by a `codex` pass on #528. (1) Re-installing no longer drops a non-STM handler a user co-located inside STM's matcher-group entry: install now scans all `PostToolUse` entries like `uninstall` — an STM-only group is refreshed wholesale (so a stale matcher updates), a shared group keeps the user's matcher + siblings and swaps only STM's handler in place, and a config that somehow holds two STM groups converges to a single handler (honoring "never duplicated" instead of leaving a duplicate that made a later re-install a misleading no-op). (2) STM's own hook is now recognized by an STM executable token *immediately followed by* a `hook` token (adjacency), not "a `hook` token anywhere **and** an STM executable anywhere", so a compound user command like `echo hook && memtomem-stm status` is no longer mistaken for STM's and overwritten/removed (both registered shapes — global `memtomem-stm hook …` and source `uv run … memtomem-stm hook …` — still match). (3) The `--apply` backup is now non-clobbering (`<path>.bak`, else `.bak.1`, `.bak.2`, …): a second apply (uninstall / re-install) previously overwrote the first backup, which for a TOML host is the only comment-preserving copy of the original (re-serialization drops comments) — destroying exactly the safety net. The original now always stays at `.bak`.
- **Escaped background auto-index/extraction exceptions are now surfaced** (#498) — background auto-index and extraction tasks were scheduled with a done-callback that only discarded the finished task, so an exception raised outside the coroutines' inner handlers (mkdir / atomic-write / genuinely unexpected errors) surfaced only as Python's non-deterministic `Task exception was never retrieved` warning at garbage-collection time. A new `_on_background_task_done` callback now retrieves such exceptions and logs a structured WARNING with traceback and `stage`/`server`/`tool` context (cancellation during `stop()` is treated as expected). Observability is logging-only by design.
- **Primary progressive store failures degrade to an uncached passthrough** (#496) — when the primary `PROGRESSIVE` path cannot build or store its first chunk, the proxy now returns the full cleaned upstream response instead of discarding an otherwise successful tool result as an internal error. The degraded response is recorded with a `progressive→passthrough_on_error` strategy label and is **not** cached, so a later identical call re-runs the pipeline and can retry progressive delivery once the pending store recovers. Transient progressive-store failures are uncommon, but when they occur the agent now keeps the full result instead of seeing an error.

## [0.1.28] — 2026-06-11

A security-hardening, correctness, and tool-selection release. A targeted audit across four issue classes — SQLite file permissions, sensitive-value caching, secret-content persistence, and extraction-call privacy — produced six security fixes. Thirteen correctness fixes address critical paths found in the implementation review (PROGRESSIVE metrics assignment, network LTM reconnects, shutdown ExceptionGroup handling) and the remaining medium and low backlog items across daemon, surfacing, compression, config, and CLI layers. Two new opt-in features instrument the tool-selection path (JSONL telemetry sink and BM25 relevance scoring), and a third hardens what the proxy advertises to MCP clients via an STM-native eligibility filter at exposure time.

Citations are the merged PR numbers; an `issue #N` reference is added for source-issue traceability where one exists.

### Added

- **Opt-in selection/execution telemetry JSONL sink** (#471, issue #467) — `SelectionTelemetry` writes per-call tool-selection events (eligible pool, scored ranking, selected set) to a configurable JSONL file when `selection_telemetry.enabled=true` (default `false`). **Behavior change**: when enabled, a JSONL file is written on every proxied tool call.
- **Deterministic BM25 tool-relevance ranking in selection telemetry** (#472, issue #466) — adds a BM25-based relevance score for each tool in the eligible pool to the telemetry record, enabling offline analysis of tool-selection quality. Inert when `selection_telemetry.enabled=false`.
- **STM-native tool-eligibility hard filter at exposure time** (#473, issue #465) — the proxy filters the advertised tool list at `tools/list` time using three eligibility axes: sustained connection failures, credential-bearing metadata, and duplicate-name conflicts within the same group. **Behavior change**: tools failing any eligibility axis are removed from the advertised set without per-call errors; `stm_proxy_health` now reports "N discovered, M advertised" to distinguish catalog size from what clients see; the connect-time skip is removed so `conn.tools` reflects the full upstream catalog.

### Fixed

- **PROGRESSIVE strategy branch no longer crashes every call** (#426) — `metrics_strategy` was unbound on the `PROGRESSIVE` branch, raising `UnboundLocalError` on every progressive tool call.
- **Network LTM transport reconnects after httpx errors** (#427) — httpx `HTTPStatusError` and `RequestError` were misclassified as internal errors; reclassifying them as transport errors lets the LTM reconnect logic kick in.
- **Shutdown no longer propagates ExceptionGroup-wrapped cancel-scope errors** (#428) — `ExceptionGroup`-wrapped AnyIO cancel-scope errors during server shutdown are now recognized and swallowed, matching the non-wrapped handling from #410.
- **`no_results_demoted` survives the surfacing stats healthy/fault split** (#429) — the skip reason was not assigned to either the healthy or fault bucket, causing it to vanish from `stm_surfacing_stats` after the #366 split.
- **Non-dict `mcpServers` in host configs no longer crashes `mms import`** (#430) — a host config file with `"mcpServers": null` or a non-dict value now yields zero candidates instead of a `TypeError`.
- **`mms health --timeout` is now honored end-to-end** (#431) — the upstream MCP probe ran without a deadline; it now shares the `--timeout` budget so `mms health` reliably exits within the requested window.
- **JSON config file loads when `MEMTOMEM_STM_PROXY__ENABLED` env var is set** (#432) — the env-var-only branch skipped `load_from_file`, so `consumer_model` and other file-only fields were silently missing; the file path is now always read first and env vars overlay it.
- **Durable feedback demotion re-applied on cache-hit path** (#433) — the in-memory demotion filter ran before the cache was consulted, so a cached response bypassed feedback demotion entirely; the filter now runs after cache retrieval.
- **LLM summary over-length responses capped to `max_chars`** (#434) — the LLM compression path returned summaries longer than `max_chars` when the model response exceeded the budget.
- **`stm_proxy_read_more` continues with the originating tool's `chunk_size` and hint preference** (#435) — `read_more` used the proxy-global defaults instead of those stored with the progressive key, causing inconsistent chunk sizing on multi-step reads.
- **Persisted AutoTuner adjustments clamped to the current band on load** (#436) — adjustments written under a previous band configuration could land outside the current band limits, breaking the per-tool adjustment contract.
- **`mms daemon stop/status` degrades on corrupted handshake fields** (#437) — malformed or missing fields in the daemon socket response raised an unhandled exception; the ops CLI now logs a warning and returns a degraded status.
- **Leaked LTM child process swept up when adapter teardown unwinds cross-task** (#438) — if the LTM child was spawned by one task and the cancel scope unwound in a sibling task, the child was never terminated; `_stop_adapter()` now guards against this.
- **Extractor nulled on stop; `_context_query` sanitized on cache miss** (#439) — the `ContextExtractor` was retained after `ProxyManager.stop()`, holding a live embedding session; `_context_query` could carry stale content into the next unrelated call on the cache-miss path.
- **`InMemoryPendingStore` eviction order kept in sync across `put`/`touch`/`delete`** (#440) — the LRU eviction heap could diverge from the store map after `touch` or `delete`, silently evicting the wrong entry.
- **URL userinfo redacted from LTM connection log lines** (#441) — the LTM MCP command or URL was logged verbatim; credentials embedded in a network transport URL were visible in INFO logs.
- **TOC budget forwarded, scorer length guarded, all-empty BM25 sections handled** (#442) — three compression edge cases: the SELECTIVE/Hybrid TOC budget was not propagated to the inner compressor; the BM25 scorer crashed on zero-length section text; an all-empty-body sections list produced a silent empty ranking.
- **`mms hook` skips compression below the sentinel budget and offloads spawn** (#443) — compression was attempted even when the result was at or below the no-op sentinel; daemon spawn was synchronous and could block the hook timeout path.
- **Daemon `start` respawns capped, response drain bounded, sub-second idle timeouts honored** (#444) — unbounded respawn loops on repeated start failures could spin indefinitely; the response drain had no timeout; `idle_timeout_seconds < 1` was silently rounded to zero (immediate exit).
- **`mms proxy` CLI config-file handling aligned with server startup; atomic `.mcp.json` writes preserve file mode** (#445) — `--config` was not applied before the config file was loaded in some subcommands. **Behavior change**: atomic `.mcp.json` writes now preserve the original file mode.
- **Unknown names in `mms project enable` rejected; ambiguous `project show` refused** (#446) — `project enable <name>` silently no-oped on an unregistered name; `project show` with a name matching multiple entries returned the first match. **Behavior change**: `mms project enable <unknown>` now exits non-zero.
- **Startup warns when surfacing is enabled but the proxy is disabled** (#447) — the combination was silent; the proxy now logs a WARNING so operators know surfacing events will never fire.
- **Proxy degrades on third-party API drift in tool registration and tracing** (#448) — unexpected `None` values from an upstream's `tools/list` or tracing calls now degrade gracefully instead of raising `AttributeError`.
- **`_take`'s unreachable container machinery removed; truncate fallback unified** (#449) — dead code paths in the compression `_take` helper and a duplicated truncate fallback were removed.
- **Freed budget refilled after `_json_key_truncate` drops keys** (#450) — keys dropped by the key-truncation pass freed space that was not credited back to the compressor budget, causing under-utilization on the subsequent fill pass.
- **Injection scan bounded honestly across full payload** (#451) — the comment claimed a "20 k char cap" but the scan ran on the full injection string; it now scans the first 20 k chars plus a head+tail window on longer inputs.
- **Hybrid ordering validated; zero model budgets rescued; env overrides named in load warnings** (#452) — `ProxyConfig` now rejects invalid hybrid ordering at load time; a zero `model_budget` is reset to the default instead of crashing; env-override load warnings name the environment variable. **Behavior change**: configs with invalid hybrid ordering are rejected at startup.
- **Concurrent `sync --apply` / `import --apply` serialized behind a cross-process write lock** (#457) — simultaneous invocations raced on the registry and sidecar; a 10-second lock acquisition timeout now serializes them, returning an error to the second caller if the lock is not acquired in time. **Behavior change**: a concurrent `--apply` fails with a lock-timeout error after 10 seconds instead of silently corrupting state.

### Security

- **SQLite store files set to mode `0600` at creation** (#458, issue #453) — the feedback, progressive, and pending SQLite files were created with the process umask (typically `0644`), making them world-readable. All three stores now `os.chmod` to `0o600` on first open.
- **Secret-looking responses never persisted to the response cache** (#460, issue #455) — the privacy scan ran on the raw upstream response but the cache stored the result regardless; a response flagged as credential-bearing now bypasses the cache write, and existing rows carrying the detection marker are purged once at `ProxyCache.initialize()`.
- **LLM routing gated on credentials only — emails are PII, not secrets** (#461, issue #456) — the privacy router sent any email-address-bearing response through the LLM path, which could persist a sanitized form; emails are now treated as PII (a logging concern) rather than secrets (a routing concern), so they no longer trigger the LLM fallback. **Behavior change**: email-only responses are no longer routed through the LLM compression path.
- **Auto-index and extraction never persist secret-looking content** (#462, issue #454) — the extraction LLM call was gated on privacy, but the raw candidate text was written to the pending store before the call; the store write is now skipped for credential-bearing candidates, and auto-index applies the same guard.
- **Credential scan runs before the extraction LLM call** (#463) — the privacy scan order was inverted: text was sent to the LLM and the scan ran on the result; the scan now runs first and short-circuits to skip the LLM on a hit.
- **Memory-ops filenames slugged; private directory and file modes enforced** (#464, issue #453) — persisted memory filenames now use a safe slug derived from server/tool names instead of raw strings, preventing path-traversal via crafted tool names; the memory-ops directory is created at `0o700` and files at `0o600`.

### Internal

- Decline policy for third-party automated promotional and badge PRs added to `CONTRIBUTING.md` (#424).
- Reference guides for `mms stats`, `mms status`, `mms remove`, and new config parameters updated and modernized (#425).
- The sync-SQLite-on-event-loop invariant documented inline at every store write path (#459).

## [0.1.27] — 2026-06-04

A small feature release: proactive surfacing can now be scoped per upstream.
`UpstreamServerConfig.surfacing_enabled` — toggled with `mms surfacing <server>
[on|off]` and shown in `mms status` — opts an upstream's tool responses in or out
of the SURFACE stage from the shared `stm_proxy.json`, so every MCP client
proxying through the same `mms` sees one consistent scope. Disabling skips
surfacing (and the LTM search) for that upstream before the engine runs.

### Added

- **Per-upstream surfacing toggle** — `UpstreamServerConfig` gains a `surfacing_enabled` flag (default `true`), and `mms surfacing <server> [on|off]` toggles it in `stm_proxy.json` (`mms status` renders it per server). Disabling an upstream short-circuits proactive surfacing for every tool on that server *before* the LTM search runs. It is enforced in `ProxyManager`, which reads the hot-reloaded proxy config — not the `SurfacingEngine` relevance gate, which is built once at startup from the top-level `SurfacingConfig` and never sees per-upstream config — and is counted as a new healthy `upstream_disabled` reason in `stm_surfacing_stats`. Because the flag lives in the shared proxy config rather than per-client `env`, every MCP client proxying through the same `mms` sees one consistent scope, unlike the existing `MEMTOMEM_STM_SURFACING__EXCLUDE_TOOLS` glob (which also matches `server__tool` but must be carried in each client's env). `docs/surfacing.md` now documents both the per-upstream toggle and the server-qualified `exclude_tools` glob, and corrects the circuit-breaker ordering in the surfacing sequence diagram.

## [0.1.26] — 2026-06-03

A correctness and surfacing-quality maintenance release completing the
proxy/surfacing review-fixes track (#412–#417): the proxy cache no longer
serves a response whose progressive/selective retrieval key has already
expired, surfaced memories expose a per-memory id so an agent can rate or
invalidate them individually, and short tool-call queries now surface instead
of silently dropping. Also drops a dead `min_response_chars` key from the
`mms init --lang ko` preset.

### Changed

- **Surfaced memories expose a per-memory `memory_id` for feedback** (EN-2/3) — each injected bullet now renders its `chunk.id` as a backticked token, and the feedback preamble adds a batched `stm_surfacing_feedback(ratings=[{"memory_id": ..., "rating": ...}])` example alongside the single-call one, so an agent can rate (and invalidate) individual memories rather than the whole surfacing event. **Behavior change**: the injected bullet format gains a `` `id` `` segment between the namespace badge and the `[bucket]` label; parsers keying on the exact `**source**{ns} [bucket]:` shape must account for it (the preview still follows `[bucket]: `). Injection-size truncation now pins the whole feedback preamble and drops body bullets on whole-line boundaries so a `memory_id` token is never severed mid-string. Under the default `result_format="compact"` the rendered id is a content-derived surrogate (`sha256(content)[:16]`), which drives STM-side invalidation but not the LTM `increment_access` boost; set `result_format="structured"` for the real `chunk_id` end to end.

### Fixed

- **Proxy cache no longer serves a response whose retrieval key has expired** (#412) — a progressive first-chunk and a SELECTIVE/HYBRID table-of-contents each mint a key into a process-local pending store, but the proxy cached that pre-surfacing `compressed` payload under the cache TTL (3600s) — longer than the pending store's (progressive 1800s, selective 300s) and unable to survive a restart. A later cache hit then returned a TOC / first-chunk whose `stm_proxy_read_more` / `stm_proxy_select_chunks` key was already dead, losing the response tail with no recovery. The cache now skips storing any compressed response carrying a transient-key marker (`PROGRESSIVE_FOOTER_TOKEN` or a `selection_key` JSON field) and purges such legacy rows once in `ProxyCache.initialize()`; the next identical call re-runs the pipeline and mints a fresh, live key. A false positive only costs one un-cached response (re-fetched on the next call), never correctness; progressive passthroughs and truncate fallbacks mint no key, carry no marker, and stay cacheable.
- **`mms init --lang ko` no longer writes a dead `min_response_chars` key** — the KO token-aware preset emitted a top-level `min_response_chars: 230`, but `ProxyConfig` has no such field (it lives only on the nested `ExtractionConfig`, default `500`), so pydantic's default `extra="ignore"` silently dropped it on load — an advertised budget that never applied. Removed it from the preset, the `--lang` help text, and `docs/configuration.md`; the other KO fields (`chars_per_token`, `default_max_result_chars`, per-server `max_result_tokens`) were and remain effective. The `--lang ko` CLI test now round-trips the written config through `ProxyConfig.load_from_file` and asserts the *effective* fields, so a future silently-dropped preset key fails loudly instead of passing a raw-JSON-only check.
- **Short tool-call queries surface instead of silently dropping** (KR-4.2) — `ContextExtractor` appended the tool name to clear `min_query_tokens` only when argument extraction yielded *nothing*. A short-but-non-empty extraction — e.g. `read_file {"path": "/etc/hosts"}` tokenizing to `"etc hosts"` (2 tokens, below the default floor of 3) — produced no query, so surfacing never fired for it. The fallback now also fires when the extracted tokens alone fall below `min_query_tokens`, appending the tool-name token(s) after the deterministic argument scan. Queries that already clear the floor are untouched, and a query still too short even with the tool name (e.g. a one-token tool) is still rejected. Trade-off: a marginal query now consumes a surfacing rate-limit / cooldown slot.

## [0.1.25] — 2026-06-02

A small maintenance release: the standalone `mms` MCP stdio server now exits
cleanly when the client closes the connection, instead of surfacing a benign
AnyIO teardown error as an unhandled exception.

### Fixed

- **`mms` server shuts down cleanly on stdio EOF** (#410) — when an MCP client (Claude Code, Codex, etc.) closes the stdio transport, the AnyIO task group occasionally raised `RuntimeError: Attempted to exit a cancel scope that isn't the current task's current cancel scope` (and the sibling "different task than it was entered in" variant) during teardown. `mcp.run()` is correct by then — the only work left is process exit — but the error propagated out of `server.main()` and was logged via `logger.exception(...)` as an unhandled crash, alarming operators tailing logs and producing a non-zero-looking shutdown. `main()` now recognizes the two known AnyIO cancel-scope-shutdown messages, logs them once at WARNING as ignored, and returns 0; any other `RuntimeError` keeps the original `logger.exception(...)` + re-raise path so genuine failures are not masked. Regression coverage in `tests/test_server_tools.py` pins both shutdown-message variants to the swallow path and an unrelated `RuntimeError` to the re-raise path.

## [0.1.24] — 2026-05-31

This release extends proactive memory surfacing to **Claude Code's built-in tools** through `mms hook` and a warm background daemon, adds a **network transport** for the LTM connection, makes response **compression query-aware and its JSON tiers safer** (the JSON-emitting tiers now return strictly-valid JSON and degrade monotonically, staying within budget except SELECTIVE's documented zero-preview-floor exception), and lands a broad surfacing-quality pass — relevance buckets, persisted auto-tuning, richer feedback ratings — alongside several query-privacy controls.

Citations are the merged PR numbers; an `issue #N` reference is added for source-issue traceability where one exists.

### Added

- **`mms hook` surfaces memories for built-in tools** (#378, #383) — injects relevant LTM memories for Claude Code's native tools (not only MCP-proxied servers) and can compress oversized Bash tool output inline via `updatedToolOutput`.
- **Warm surfacing daemon for `mms hook`** (#379, #380, #381, #382) — a lock-guarded background daemon keeps the embedding scorer and LTM session hot across hook calls, auto-spawned on first use and keyed by config fingerprint. **Behavior change**: daemon mode defaults on (`use_daemon=True`).
- **Network LTM MCP transport** (#398) — surfacing can reach the LTM server over a network transport, not just a local stdio subprocess.
- **Query-aware compression** (#386, #393, #394) — SELECTIVE / Hybrid / SCHEMA_PRUNING / SKELETON rank their table-of-contents by relevance to the active query, and the manager's relevance scorer is injected into the SelectiveCompressor.
- **Surfacing tunability + bootstrap readiness** (#324, #325, #326, #331, #332, #333, #336) — `_context_query` threading, `result_content_max_chars` / `preview_max_chars` knobs (applied to the assembled preview), per-tool feedback + auto-tune readiness in `stm_surfacing_stats`, AutoTuner `min_score` adjustments persisted across restarts, and readiness surfaced via `stm_proxy_health`.
- **Richer surfacing feedback** (#370, #373, issue #353) — `stm_surfacing_feedback` accepts batched per-memory `ratings`, and a new `partially_helpful` rating sits between `helpful` and the negatives with split helpful/negative AutoTuner bands.
- **`mms health` probes LTM reachability** (#356, #358, issue #349) — actively checks the configured LTM MCP command, and surfacing logs a one-shot WARNING when LTM is unreachable instead of silently disabling.

### Changed

- **Surfaced memories render relevance buckets, not raw scores** (#400, issue #360) — lines show `[weak]` / `[related]` / `[strong]`. **Behavior change**: read buckets, or `stm_surfacing_stats` for raw scores.
- **Surfaced sources show `parent/basename` and honor `default_namespace`** (#399, issue #359) — nested sources disambiguate by one parent directory. **Behavior change**: default-namespace results now carry a `[default]` badge.
- **`injection_mode` default `prepend` → `append`** (#355, issue #348) — the old default silently disabled surfacing on the progressive-delivery path. **Behavior change**: memories now append by default; explicit `prepend` is unaffected.
- **`min_score` default `0.02` → `0.03`** (#329, #330) — raises the surfacing floor per the F2 sweep; marginally fewer low-score memories surface.
- **AutoTuner bounds are configurable and validated** (#392) — the AutoTuner's `min_score` adjustment range is now operator-configurable and validated at load time, and pinned per-tool adjustments can be purged.
- **Observability/admin MCP tools are opt-in** (#343, issue #228) — `MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS` defaults to `false`; only the four model-facing STM tools are advertised unless re-enabled.
- **`stm_surfacing_stats` splits healthy vs fault skips and per-tool vs global readiness gaps** (#365, #366, issue #351). **Behavior change**: tooling scraping the old single skip-reason header must read the two new headers.
- **`ProxyConfig.default_compression` is now honored** (#300, issue #292) — previously declared but never read. **Behavior change**: configs that set it but omitted per-server `compression` now follow the global default.

### Fixed

- **Compression tiers degrade safely — valid output, monotonic, budget-aware** (#384, #390, #395, #396, #397, #401, #402, #403, #405, #406, #407) — held Truncate invariants (len≤max_chars, valid JSON, preserved content); routed multi-array dicts to SCHEMA_PRUNING by summed length; budget-filling, monotonic final tiers for SchemaPruning and FieldExtract (valid JSON) and Skeleton (valid, heading-preserving — not JSON); NaN/Infinity sanitized to `null` so the JSON tiers stay strictly parseable; Hybrid overshoot falls back structurally instead of raw-slicing JSON; standalone SELECTIVE shrinks previews rather than dropping entries (its two-phase TOC may still exceed budget at the zero-preview floor — the documented trade-off); and the FieldExtract final tier + `_compress_json` router degrade monotonically.
- **Compression retention ladder** (#385) — unified heading detection, re-checked the truncate-fallback ratio, and threaded `context_query` through the ladder.
- **Surfacing query extraction + dedup** (#387, #388, #389) — tokenized Grep/Glob patterns and stabilized query extraction, matched `write_tool_patterns` against the full `server__tool` name, and reclaimed cache-hit memory IDs into the session-dedup set.
- **Repeated negative feedback locally demotes memories** (#404) — memories with repeated `not_relevant` / `already_known` across distinct events are filtered before injection (STM-side only; configurable via `feedback_demotion_enabled` / threshold).
- **AutoTuner treats `already_known` as negative feedback** (#354, issue #347). **Behavior change**: per-tool adjustments learned via the old ratio re-converge over subsequent feedback.
- **Surfaced-memories block survives truncation and enumerates valid ratings** (#357, issue #350) — the surfacing ID and rating spec move above the bullet list so truncation can't drop them.
- **LTM connection robustness** (#294, #337, #338, #344, #377) — heal the MCP session after outer-timeout cancellation, type adapter outcomes for distinct skip labels, defer the LTM client start to the first RPC, fix initial upstream connection cleanup, and guard legacy feedback ratings before dispatch.

### Security

- **Query-text privacy controls** (#367, #368, #369, #391, #327; issue #352) — the INFO log no longer leaks the extracted query (preview moved to DEBUG); `surfacing_events.query` ages out after `query_retention_days` (default 30); opt-in `persist_query_text=False` stores a `sha256:` digest; secret-bearing queries are hashed on the proxy persist path; and the privacy scan now covers the full payload rather than the first 10K chars.
- **LLM compression scans for secrets first** (#293, issue #289) — `llm_summary` runs the privacy patterns before any outbound call and short-circuits to truncate on a hit (`privacy_scan_enabled`, default on).

### Internal

- `CircuitBreaker.opened_at` exposed as a public read-only property (#342, issue #277); proxy/manager progressive store widened to the `PendingStore` protocol with a non-None embedding-base-URL assertion (#374, #375, issue #164); mypy union-attr cleanup (#376); a `bench_qa` `s11` min_score sweep harness (#328); a guard rejecting module-level POSIX-only stdlib imports (#346, issue #302); compression docs for mode-aware surfacing on the progressive path (#323); a test pin for `auto_tune_adjustments` in bootstrap readiness (#335); and docs/test pins for the inert auto-index path, the cross-referenced stdio LTM transport site, the LTM-bypasses-pipeline note, and the Stage 4 inert claim (#339, #340, #341, #345).

## [0.1.23] — 2026-05-06

This release lights up **Windows as a gating CI platform**. Issue #302 ran a multi-week ladder (#303–#319, #321) shaking out Windows-specific bugs across the cli, the file-IO utilities, the surfacing feedback store, and ~10 test sites that assumed POSIX-shaped HOME / file-mode / monotonic-clock semantics. With every rung green, #320 PATCHed `main`'s required-status-checks to require `lint (windows-latest)` and `test (windows-latest)` — Windows is now a first-class supported platform, not an informational matrix axis. There are no new features; v0.1.23 is the first wheel published with Windows officially under CI gate.

### Fixed

- **`_run_claude_mcp` subprocess now pins UTF-8 on Windows** (#303) — `subprocess.run` inherits the system codepage on Windows (`cp949` on Korean locale, `cp1252` on Western European, etc.), so any MCP discovery output containing non-ASCII bytes (server names, descriptions, tool docstrings) decoded with `mojibake` and `mms add --from-clients` / `mms import` either raised `UnicodeDecodeError` or silently round-tripped garbled strings into the registry. `subprocess.run` calls in `cli.proxy._run_claude_mcp` now pin `encoding="utf-8"` + `errors="replace"` explicitly so the byte stream is interpreted the way the upstream MCP client emits it (UTF-8 across all four host scanners) regardless of the operator's system locale. `errors="replace"` (not `"strict"`) is deliberate: a corrupted byte from a misconfigured upstream should surface a `?` in the parsed output rather than crash a multi-host import that's otherwise succeeding. POSIX behavior is unchanged because POSIX defaults are already UTF-8.

- **`utils/fileio` retries `os.replace` on Windows transient `WinError 5`** (#302 P1d, #307) — `os.replace(tmp, dest)` is the atomic-write substrate under every TOML write in mms (`registry.toml`, `import_state.toml`, `stm_proxy.json`, the surfacing feedback store, the pending store) and the proxy metrics DB rotation. On Windows the call intermittently raises `PermissionError: [WinError 5] Access is denied` when an antivirus or indexer briefly holds the destination open — POSIX `rename(2)` would just succeed against an open destination, but Windows `MoveFileEx` doesn't. The replace path now retries up to 5 times with 10ms exponential backoff before re-raising; the retry budget is bounded so a *real* permission error (truly read-only file, ACL deny) still surfaces within ~310ms instead of looping. POSIX and macOS hit the success path on the first attempt with zero behavior change. Follow-up #318 widens the test reader to tolerate transient `PermissionError` from the same race in test fixtures, and #321 yields 1ms per reader iteration so the reader thread can't starve the writer's retry window when the writer is itself doing the retried `os.replace`.

- **`mms add --args` tokenizer is now backslash-safe on Windows** (#302 P1e, #314) — the `--args` flag accepts a single string and tokenizes it via `shlex.split` so users can paste a multi-arg command line. POSIX `shlex` treats `\` as an escape, which is the right default for `--args "/path/to/file with space"` on Linux/macOS, but on Windows it consumes path separators in `--args "C:\path\to\server.exe --port 1234"` and produces `C:pathtoserver.exe`. The cli now branches on `sys.platform == "win32"` and passes `posix=False` to `shlex.split`, which keeps `\` literal and treats `"..."` as the only quoting form — matching cmd.exe / PowerShell semantics. Cross-platform CI now exercises both paths so the POSIX path doesn't regress.

- **Surfacing feedback store recent ordering is now deterministic on tied `created_at`** (#302 P1e, #316) — `feedback_store.recent(limit=N)` previously returned rows in insertion order *until* two rows shared the same `created_at` Unix timestamp, at which point SQLite's `ORDER BY created_at DESC` ordering became implementation-defined. POSIX `time.time()` provides nanosecond resolution that practically never collides; Windows `time.time()` ticks at ~15.6ms (the system timer), so two feedback writes inside one operation routinely tied. The query now sorts by `(created_at DESC, rowid DESC)` so the secondary sort lands on insertion order regardless of clock resolution. Surfaced via the test suite on Windows but the fix is platform-agnostic correctness — POSIX users with batch writes inside a single timer tick benefit too.

### Changed

- **Windows is now a required CI status check on `main`** (#320) — `lint (windows-latest)` and `test (windows-latest)` were added as informational matrix axes in #304 and graduated to required-status-checks via the GitHub branch-protection API once #302 went green. Future PRs that break Windows fail the gate before merge instead of accumulating Windows-only debt against an advisory leg.

### Internal

- **`windows-latest` matrix axis added to lint + test workflows** (#304) — informational only at first; promoted to required by #320.
- **`set_home` test helper + 10-site HOME-patch sweep** (#305) — replaced direct `os.environ["HOME"] = ...` with a context-manager helper that round-trips the `USERPROFILE` env var Windows actually consults, so tests that exercise `~/.mms/` paths don't silently read the developer's real home dir on Windows. #310 tightened the helper's undo contract for the case where `HOME` was absent before the test set it.
- **NTFS mode-bit assertions skipif'd on Windows** (#306) — `os.stat(...).st_mode & 0o077` checks against `0o600` for sensitive sidecar files (`import_state.toml`, etc.) are POSIX-only — NTFS doesn't track POSIX mode bits and Python returns synthetic values. The assertions are now skipped on `sys.platform == "win32"` rather than re-implementing the equivalent ACL check (which would test the OS, not the writer).
- **Test platform-detection unified on `sys.platform == "win32"`** (#309, #312, #313) — replaced the mix of `os.name`, `platform.system()`, `sys.platform.startswith("win")`, and `is_windows()` helpers with one idiom across the test tree. #313 restored an `import os` line that the convention sweep over-removed.
- **`tests/test_qa_round3` reads docs with `encoding="utf-8"`** (#302 P2, #315) — `Path.read_text()` defaults to the system codepage on Windows, so QA round-3 fixtures containing Korean comments raised `UnicodeDecodeError` on `cp949`. Now pins UTF-8 at every test-side `read_text` call (production code already pinned encoding via #303 and prior).
- **Two timer-tick races fixed on Windows** (#317, #319) — `pending_store.touch` and the compression-key TTL test both compared `time.monotonic()` deltas against thresholds smaller than Windows' ~15.6ms timer tick and intermittently saw 0ms gaps. Both tests now sleep above the platform's tick floor before the assertion.
- **`utils/fileio` reader thread tolerates `PermissionError`** (#318, follow-up #321) — companion to #307's writer retry: when the writer is in its retry window, the reader could observe the destination in a transient access-denied state. The reader now treats `PermissionError` the same as "file not yet visible" and retries on its own polling loop. #321 added a 1ms `time.sleep(0.001)` yield per reader iteration so the reader doesn't tight-loop the writer's retry window into starvation under Windows' coarser scheduler.

## [0.1.22] — 2026-05-02

This release lands the full **mms host-config management surface** (RFC v0.3 Workstreams 1–3) — `mms project`, `mms import`, and the `mms host` subgroup (`status`/`scan`/`sync`). Together they form the read→reconcile→write-back loop for keeping host MCP configs in sync with the mms registry.

### Added

- **`mms project` subgroup — W1 of project-scoped MCP management RFC v0.3** (#278) — five Click subcommands (`init`, `show`, `list`, `enable`, `disable`) that manage *which MCP servers a given project sees*, separate from the STM proxy gateway config. State lives in a new dotdir, `~/.mms/`, with three TOML files: a global registry (`~/.mms/registry.toml`, secrets in env, gitignored), an auto-managed projects index (`~/.mms/projects.toml`, gitignored), and per-project enabled-MCP lists (`<project>/.mms/project.toml`, commit-recommended). All three start at `schema_version = 1`; `mms upgrade-config` (the migration entry point per RFC §16) is a W2+ separate code path. `~/.mms/` is intentionally separate from `~/.memtomem/` — STM proxy bootstrap (`stm_proxy.json`) and mms project state (`registry.toml`) are *fully disjoint mutation paths* in W1: `mms add` writes only to `stm_proxy.json`, and `mms import --apply` writes only to `registry.toml`. The registry stays empty until `mms import` populates it; `mms project enable X` against an empty registry surfaces a *friendly error* pointing at `mms import --from <host>` instead of crashing — the literal text is pinned by tests so any rewording is a single-place edit. Project detection (used by `show` / `enable` / `disable` without `--project`) walks parents in fixed order: `.mms/project.toml` marker → `.git` directory or worktree file → cwd fallback (anonymous). A marker beats git even if git is closer to cwd, since markers are explicit declarations and git roots are inference; malformed markers raise rather than silently falling through to git/cwd, per RFC §6.1. Pydantic models reject unknown TOML fields (`extra="forbid"`) so a typo in `[project]` or `[mcp]` fails loud at load time. Adds `tomli-w >= 1.0` to dependencies for writes (reads stay on stdlib `tomllib`); `tomlkit` would have brought a comment-preservation feature with no W1 use case.

- **`mms import` command — populate the registry from existing host configs** (#279) — RFC §7.2. Reads MCP definitions out of Claude Code (`~/.claude.json` user + per-project + `<cwd>/.mcp.json`), Cursor (`~/.cursor/mcp.json` user + project), Codex CLI (`~/.codex/config.toml` under `[mcp_servers.<name>]`), and Claude Desktop (macOS only) and writes them to `~/.mms/registry.toml`. `--from all` (default) iterates every host scanner; `--plan` (default mode) is a dry-run with secret env values redacted in stdout, `--apply` writes the registry, `--show-imported` reveals secret values in `--plan` output for a verify-before-apply flow. Secret classification is two-signal per RFC §7.2.1: key pattern (`*TOKEN*`, `*KEY*`, `*SECRET*`, `*PASSWORD*`, `*PASS*`, `*AUTH*`, `*CREDENTIAL*`, `*API_KEY*`, case-insensitive substring; hits even on short values like `API_KEY=test`) OR value heuristic (length ≥ 32 AND base64- or hex-charset; catches opaque tokens under unusual key names). When the same name appears twice (across hosts in one `--from all` run, or already in the registry), reconciliation is **first-import-wins** — identical re-imports are idempotent (no-op + `Already up to date.`), differing entries are reported as conflicts and skipped without overwriting. Dangerous env keys that could enable code injection through proxied subprocess (`LD_PRELOAD`, `DYLD_INSERT_LIBRARIES`, `PYTHONPATH`, `NODE_OPTIONS`, etc.) are filtered from every imported entry regardless of host. The five shape-agnostic helpers that previously lived privately in `cli/proxy.py` (`_DANGEROUS_ENV_KEYS`, `_BLOCKED_IMPORT_NAMES`, `_desktop_config_path`, `_read_json_safely`, `_is_self_reference`) now live in `mms/import_hosts.py` as the single source of truth and `cli/proxy.py` re-imports them — `mms add --from-clients` continues to work unchanged. Linux/Windows host paths for Claude Desktop are out of W1 scope; missing host configs are silently treated as "no candidates" so `--from all` always works as long as at least one host has something to import.

- **Drift-hash foundation: canonical form + sidecar baseline** (#280) — W2 PR1, RFC §5.2. Lays the substrate every later W2/W3 command builds on: a `compute_drift_hash(server)` function that hashes the *meaningful* shape of an `MCPServer` entry — `command + ordered args + key-sorted env`, *excluding* the `prefix` field — into a `sha256:<16hex>` string, plus a per-mms sidecar TOML at `~/.mms/import_state.toml` that records `(drift_hash, drift_hash_version, last_imported, source_label)` per registry entry. Cross-host equivalence is a load-bearing property: the same `github` MCP entry hashes byte-identical across the four host config formats (Claude Code JSON, Cursor JSON, Codex TOML, Claude Desktop JSON) — pinned by `test_canonical_form_byte_equal_across_hosts`. The sidecar's `IMPORT_STATE_SCHEMA_VERSION` is decoupled from the registry's `SCHEMA_VERSION` (verified by both-direction monkeypatch tests) so a future migration can bump one without touching the other. `drift_hash` and `drift_hash_version` are validated by `Field(pattern=r'^sha256:[0-9a-f]{16}$')` and `Field(ge=1)` so a corrupt sidecar fails fast at load time. Behavior change: none — this PR ships infrastructure only; no code path yet writes the sidecar, that lands in #281.

- **Wire drift-hash into `mms import --apply` + idempotent backfill** (#281) — W2 PR2. Stamps `~/.mms/import_state.toml` (mode `0o600`) on every accepted candidate during `mms import --apply` — closing the path from "import succeeds" to "next sync can detect drift". The `idempotent` candidate path now also backfills missing sidecar rows (rather than being a pure no-op): if a candidate's name is in the registry but absent from the sidecar — possible after a crash mid-write, a manual sidecar delete, or when upgrading from a pre-PR2 install — the row gets stamped with the same single `now` capture used by genuinely new candidates, so all rows in one apply share one `last_imported` timestamp (single-timestamp invariant). Backfill `source_label` reflects the *current observing host* rather than the original import host: the host scanner only sees what's present *now*, and "original import host" isn't recorded recoverably; a baseline imported via Claude Code that later only appears at Cursor will backfill with `source_label = "Cursor (user)"`. This is asymmetric to a fresh first-import (which uses the actual current scanner host) by design — pinned by `test_backfill_source_label_uses_current_observing_host`. Mixed new+backfill in one apply emits both `Wrote N new entr[y/ies]` and `Backfilled M sidecar row[s]`. Test setup gotcha: pre-seeding the registry directly via `save_registry` does NOT yield idempotent classification because the host scanner derives `prefix` independently — only path to a real idempotent candidate in tests is first-apply via the real scanner, then mutate.

- **`mms host status` — drift bucket inspection** (#282) — W2 PR3, RFC §7.3. New `host` Click subgroup whose first command, `status`, classifies every registry entry against the sidecar baseline into one of four states: `unchanged` (host scan finds it AND canonical hash matches the baseline), `changed` (host scan finds it but the hash differs — host config was edited externally), `removed_at_host` (registry has the entry, sidecar has the baseline, but no host scanner finds it), or `no_baseline` (sidecar lacks a row for this entry OR the sidecar's `drift_hash_version` doesn't match the running mms's `HASH_VERSION`). Read-only: no writes anywhere, exit code is always 0. Text output renders `unchanged` + `changed` rows as a 3-column table (NAME / STATE / SOURCE), with `removed_at_host` and `no_baseline` as footer counts in PR3 (PR4 promotes `removed_at_host` to the table). `--json` always emits a 4-key summary (one count per state) plus per-entry rows with name + state + `source_label` + `baseline_hash` + `current_hash` + `last_imported`; `current_hash` is uniformly the *host's* view across all four buckets (recomputed per call from the matched candidate, or `None` if no host has the entry) — pinned by `test_current_hash_is_host_view_across_buckets`, after a review caught an initial bucket-asymmetric implementation. The 4-state design (vs. 2 obvious states) is load-bearing: `import_state.entries[name]` can `KeyError` along three real paths PR2's backfill alone doesn't close — manual sidecar edits, atomic-write race windows, and pre-PR2 installs that upgrade and call `mms host status` before any subsequent `mms import --apply`. `no_baseline` is the explicit recovery bucket whose actionable hint is `mms import --apply` to stamp; same bucket gates future `HASH_VERSION` bumps so a v1 baseline against a v2 binary fails loud rather than silently miscomparing as "always changed". When the same name appears in multiple host configs, `_select_candidate_by_name` is two-pass: Pass 1 prefers the candidate whose `source_label` matches the sidecar's `baseline.source_label` (= the import-time host); Pass 2 falls back to first-seen across `ALL_HOSTS`. This pins the comparison axis to the import-time host so mirroring an entry into a second host doesn't flicker between `unchanged` and `changed` between runs.

- **`mms host status` table now includes `removed_at_host` rows** (#283) — W2 PR4. Promotes `removed_at_host` from a footer-only count into a main-table row alongside `unchanged` and `changed`. Single-function edit in `_render_text()`: filter widened to include `removed_at_host` (3 states now in `main_rows`) plus `STATE` column width `:<10` → `:<16` (longest state name = 15 chars + 1 pad). The footer count and `_FOOTER_REMOVED_AT_HOST_TEMPLATE` text are **frozen verbatim** as backwards-compat anchors: PR3 already used the footer count as a downstream signal, and removing it would silently break tooling that grepped PR3's output. Footer/table duplication is intentional. JSON shape (`_render_json` + `_classify` per-row dict) is untouched — JSON consumers always saw `removed_at_host` rows in the entries array; this PR is purely a text-mode UX change. New test `test_status_only_removed_at_host_renders_table` pins the new reachable code path where `unchanged + changed == 0` and `if main_rows:` opens for `removed_at_host`-only output. Row ordering still uses `registry.servers` insertion order (registry.toml file order) rather than state-priority sort — wait-for-signal: reopen if a user reports "missed a single `removed_at_host` buried among many `unchanged`".

- **`mms host scan` — host-side discovery surface** (#284) — W2 PR5, RFC §7.3 third command. Read-only inventory of every MCP entry visible to mms across the four host configs. Three columns: NAME / HOST / IN_REGISTRY. Complements `mms host status` along an orthogonal axis: scan is **host-anchored** (every host occurrence is a row), status is **registry-anchored** (every registry entry is a row). When the same name appears in multiple host configs, scan emits *every* occurrence (full inventory); status's first-match-wins is an axis difference, not an inconsistency. Four design choices each test-pinned: (1) same-name multi-host = full inventory, (2) `IN_REGISTRY` = name-match only (shape comparison delegated to status's `changed` bucket), (3) `Yes`/`No` rendering (universal terminal encoding — no Unicode glyphs that misrender on Windows / minimal terminals), (4) `--json` summary keys are `total` / `in_registry` / `new_at_host`, with `new_at_host` as **complementary symmetry** to status's `removed_at_host` (same boundary, opposite direction). `--from <host>` filter accepts the same case-insensitive choices as `mms import --from` (`claude-code` / `cursor` / `codex` / `claude-desktop` / `all`) so users get symmetric UX between the two commands; the choice list is derived from `ALL_HOSTS` rather than hard-coded so a future fifth host scanner is picked up automatically. Pluralization uses the existing `_ies_or_y` helper for `entr{y/ies}` plus a parallel `host`/`hosts` guard (the prior summary line "1 entries across 1 host" had a pluralization bug pinned by an existing test as a contract — fixed in the same PR). Empty-with-filter output reads `No MCP definitions found in <host> configs.` (scoped to the filter, not the misleading "across host configs" generic).

- **`mms host sync --plan/--apply` — write-back surface** (#285) — W2 PR6. Closes the host-side loop opened by `status` (#282) and `scan` (#284). Reconciles `~/.mms/registry.toml` + `~/.mms/import_state.toml` with the union of host scans via four mutating buckets and two surfacing-only buckets: **ADD** new host candidates → registry insert + sidecar stamp; **REMOVE** `removed_at_host` entries → registry delete + sidecar delete (first and only command in mms that *deletes* from the registry); **BACKFILL** `no_baseline` rows with a matched candidate → sidecar stamp; **CLEANUP** pre-existing orphan sidecar entries (sidecar has the row, registry doesn't) → sidecar filter; **SKIP `changed`** entries (footer + `summary.skipped_changed`, deferred to W3 `--force`); **SKIP `orphan_no_baseline`** (registry has the entry, sidecar has no baseline, no host scan finds it — no safe action; footer + `summary.orphan_no_baseline`). Atomicity: registry write first, sidecar write second; the sidecar is filtered to `set(import_state.entries) ⊆ set(registry.servers)` so a crash between writes self-heals on the next run (orphan baselines drop; missing baselines BACKFILL). TTY+`--yes` confirmation is a **new pattern in mms**: `--apply` with a non-empty REMOVE bucket prompts `click.confirm` on a TTY (lists every entry by name + `source_label` + `last_imported` plus a tail summary of non-destructive buckets), aborts on non-TTY without `--yes` (exit 2 + clear stderr message), and when combined with `--json` always requires `--yes` regardless of TTY (a confirmation prompt cannot be answered by a JSON consumer, and mixing prompt text with JSON output corrupts machine parsing). JSON shape is fully locked: top-level `mode` (plan/apply) + `aborted` (always-emit, false in normal flow, true on TTY decline / non-TTY abort / `--json`+REMOVE-without-yes) + `plan` (7 always-emit arrays: `add` / `remove` / `backfill` / `cleanup` / `skipped_changed` / `orphan_no_baseline` / `conflicts`) + `summary` (8 always-emit counts). `summary.unchanged` and `summary.conflicts` count *different units* — registry names vs. candidate occurrences — block-commented in the JSON emitter to prevent downstream sum-across bugs. Cross-host shape-relocation contract (load-bearing): when entry X is baselined to host A, A drops X, and host B picks up X with a different shape, sync surfaces X in BOTH `summary.skipped_changed` AND `summary.conflicts` and *does not* auto-replace the registry shape — pinned by `test_cross_host_shape_relocation_does_not_replace`. Mental-model docstring tripwires (`first-time` vs `ongoing-reconciliation` phrases pinned by `test_sync_docstring_mentions_first_time_vs_ongoing` + `test_import_docstring_mentions_sync_cross_link`) prevent silent drift between `mms import` (first-time entry point, additive only) and `mms host sync` (ongoing reconciliation; only command that deletes).

- **`mms host sync --force` — re-stamp `changed` entries (full reconciliation)** (#286) — W3. Closes the W2 carry-over by adding the only path that mutates the `changed` bucket. Without `--force`, `changed` stays non-mutating exactly as `mms host sync` ships in #285. With `--force`, eligible `changed` entries are **re-stamped as a full reconciliation**: the registry entry's `MCPServer` is replaced with the current host candidate's value AND the sidecar `drift_hash` + `last_imported` are refreshed against it, atomically under the same registry-first-sidecar-second invariant `mms import` and `mms host sync` already enforce. Sidecar-only re-stamp was rejected at design time: silently retaining a stale `MCPServer` while marking drift "acknowledged" would leave every downstream consumer (`mms import` re-runs, agent runtime, `mms host status`) with the *old* shape from the registry — permanent split state between registry / sidecar / host. The confirmation prompt shows an **old/new diff** per entry (`command` / `args` / env-key set, with env values redacted and env keys sorted for diff stability across host scanners) so users give informed consent for a destructive-but-visually-subtle change (the entry name doesn't disappear). When `command` + `args` + env keys all match but env values differ (e.g. token rotation), the diff renderer collapses to a single observable-shape line plus an explicit `(env values redacted; values changed)` note — user sees *why* re-stamp is firing without the values leaking. `--force` and `--yes` are orthogonal: `--force` activates the `changed` bucket as a mutator, `--yes` bypasses the interactive prompt; `--force` alone still prompts, `--force --json` without `--yes` aborts (exit 2, `aborted: true`) — same gate REMOVE uses. **Cross-host re-stamp is deliberately blocked** (Lock-down 6): when `_classify` Pass-2 fallback found the candidate at a *different* host than the baseline source, `--force` *skips* that entry rather than silently relocating its host-of-record — exactly the failure mode `mms host sync`'s "no silent reshape" contract was meant to prevent. Cross-host count surfaces in JSON `plan.skipped_changed[i].host_relocation: bool` and a text-mode footer pointing at `mms host status` for manual review; when *every* changed entry is cross-host, the standard "use --force to acknowledge" pointer is suppressed entirely (it would be misleading — `--force` won't help any of them) and only the manual-review footer fires. JSON shape additions are **additive at the entry-field level** (existing parsers reading `skipped_changed[i]["name"]` keep working): `summary.restamped: int` (always present, default 0) and `plan.skipped_changed[i]` gains five fields (`source_label` / `baseline_hash` / `current_hash` / `last_imported` / `host_relocation`).

## [0.1.21] — 2026-04-29

### Added

- **`stm_index_stats` MCP tool — INDEX pipeline observability** (#272) — `extract_and_store` (the auto-extraction path that writes facts to LTM) now carries a per-tool counter aggregate alongside `SurfacingObservability` (#256). Until this release, INDEX activity was visible only as per-call `ExtractOutcome.facts_stored` returns that the manager discarded — operators had no aggregate view to answer "is the auto-extraction pipeline actually producing LTM writes, or is it firing on tool calls that have nothing worth storing?". The new `IndexObservability` class (`src/memtomem_stm/observability/index_observability.py`) tracks per-tool `attempts` (incremented on every call) plus a 4-label `outcomes` dict (`stored` / `dedup_skip` / `extracted_zero_facts` / `error`). The split between `extracted_zero_facts` and `dedup_skip` is load-bearing: fusing them into `stored=0` would conflate "the extractor produced no facts" with "facts were produced but already in LTM", which are architecturally distinct signals. The new MCP tool `stm_index_stats` is gated by the existing `MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS` flag (default on), advertised right after `stm_surfacing_stats`; total advertised tool count goes from 11 to 12. State is in-memory only — counters reset on process restart, mirroring `SurfacingObservability`. No quality dimension is included by design: any quality signal for INDEX would have to choose between *positive-value* (does an extracted fact later surface on a related query?) and *harm-prevented* (what fraction of writes would have leaked sensitive content absent redaction?), which are non-equivalent observables; deferring lets a future quality-signal PR scope to one or both deliberately. Wire-in is via a kwarg-only `observability=` parameter on `extract_and_store` defaulting to a no-op singleton, so any direct caller works unchanged.

- **Token-equivalent budgets for CJK / non-Latin-script workloads** (#274) — every result-size budget in STM was previously expressed in characters, and the `effective_max_result_chars()` path used a hardcoded `3.5` chars-per-token multiplier that is English-biased. For Korean / Chinese / Japanese content this produced a meaningful budget gap: empirical measurement on a 13-pair EN/KO documentation corpus from `memtomem-com` against `tiktoken cl100k_base` showed KO at 1.85 chars/token vs EN at 4.03 (KO is 2.18× denser per char), and 10 of 11 KO docs that don't trigger compression at the char gate **would** trigger at the token-equivalent threshold — a 77% silent miss on translated content. Two opt-in fields make budgets token-aware without breaking existing char-based configs: (1) **`chars_per_token`** at `ProxyConfig` (default `3.5`, English-biased), `UpstreamServerConfig`, or `ToolOverrideConfig` — set to `~2.0` for Korean-dominant content, `~1.3` for Chinese-dominant; cascading resolution is tool override → server → proxy default. (2) **`max_result_tokens`** on `UpstreamServerConfig` and `ToolOverrideConfig` — when set, takes precedence over `max_result_chars` and is converted to a char budget at gate time via the resolved `chars_per_token`. Backward compat: all existing char-based fields and defaults are unchanged; a `ProxyConfig` with no new fields produces identical `max_chars` values as before. A new `proxy/token_estimate.py` module ships a Unicode-block-weighted codepoint approximation calibrated against `cl100k_base` (`approx_tokens` + `tokens_to_chars`) — currently only `tokens_to_chars` is used at gate time; `approx_tokens` is published for a follow-up that estimates real response token counts at runtime instead of relying on the operator's static ratio. **Note for operators**: setting the same `max_result_tokens` across EN and KO upstreams bounds context spend equally but does not preserve equal information content (KO encodes the same information in roughly 1.57× more tokens at `cl100k_base`); see `docs/configuration.md` for the spend-vs-information distinction.

- **`mms init --lang ko` writes a Korean-tuned token-aware budget preset** (#275) — closes the discoverability gap left open by PR #274. PR #274 shipped the mechanism (`max_result_tokens`, `chars_per_token` at proxy/server/tool levels) but required Korean operators to manually transcribe four numeric fields per server. The new `--lang` option (and matching interactive prompt on TTY) writes the calibrated KO preset directly: `chars_per_token=1.85`, `default_max_result_chars=8500`, `min_response_chars=230` at proxy level, and `max_result_tokens=2000` + `chars_per_token=1.85` on every imported upstream. Numbers come from PR #274's empirical 13-pair EN/KO doc-corpus calibration against `cl100k_base` (median 1.85 chars/tok for KO, vs 4.03 for EN). EN (default) is intentionally a no-op — config matches code defaults exactly without per-key noise. ZH/JA placeholders are deliberately omitted until analogous corpus measurements land — guessing by typology would defeat PR #274's empirical-calibration framing. Non-TTY callers without `--lang` get EN silently (load-bearing for backward compat with existing `mms init` tests); explicit `--lang` is the scriptable path. The interactive prompt uses `questionary.select` on a TTY and falls back to `click.prompt` with a `Choice` for `MMS_NO_TUI=1` users.

- **README coverage section: what STM proxies, and what it doesn't** (#273) — adds a top-level README section that names the MCP-proxy boundary explicitly: Claude Code built-in tools (`Read`, `Write`, `Edit`, `Bash`, `Grep`, `Glob`, `WebFetch`), Cursor / Windsurf / Claude Desktop built-ins, and built-in calls inside sub-agent (`Agent` / `Task`) invocations all bypass STM. Cross-references the filesystem MCP example in Quick Start as the standard workaround for bringing file/shell operations under STM. A reader on Claude Code could previously assume STM intercepts their `Read`/`Bash` traffic; in fact STM only sees what the client routes through MCP, so a meaningful share of that traffic stays invisible. The boundary affects expected ROI relative to the README's "20–80% token savings" headline, so the section sits between Quick Start and Tutorial Notebooks where the reader has just connected and is forming a mental model of "what's covered now". Pure documentation — no code or behavior change.

### Fixed

- **`__version__` drift in `src/memtomem_stm/__init__.py` resynced to current release** — `__version__` had drifted to `"0.1.18"` while `pyproject.toml` advanced through 0.1.19 and 0.1.20 without a parallel bump. The same drift class was previously surfaced and fixed in v0.1.12 (recorded in `project_stm_v016_milestone.md`). Both files now read `0.1.21`. The duplication itself is the root cause and a follow-up to consolidate to a single source-of-truth via `importlib.metadata` is tracked but out of scope for this release.

## [0.1.20] — 2026-04-27

### Changed

- **`ProxyConfig` now rejects upstreams with empty or whitespace-only `prefix`** (#266) — `UpstreamServerConfig.prefix: str` had no min-length, so `""` validated fine and produced composed tool names like `__list_items` that surfaced in `tools/list` as visually broken entries. The empty prefix also skewed `tool_name_budget.composed_length("", t.name)` (the prefix portion is zero), so the 64-char overflow guard added in #261 underestimated the real surface name a client sees, and a single empty prefix slipped past the duplicate-prefix validator added in #265 (which only fires on collisions). A new `@model_validator(mode="after")` on `ProxyConfig` raises `ValidationError` at config load with every offending upstream key listed together — `Empty upstream prefix in upstreams: ['blank', 'spaces']` — so the user fixes them all in a single round-trip without the uniqueness validator firing as second-iteration noise. Whitespace-only (`"   "`) is treated the same as empty since both are typo classes. **Behavior change:** configs that previously loaded with broken composed names now fail at startup; hot-reload (`ProxyConfigLoader.get`) retains the previous good config on validation failure, matching the behavior introduced for #265.
- **`ProxyConfig` now rejects two upstreams that share the same `prefix`** (#265) — composed names `<prefix>__<tool>` would collide, and `ProxyManager.start()` defensively dropped the second-loaded duplicate with only a `logger.warning`, leaving operators with mysterious missing tools and a buried log line as the only signal. A new `@model_validator(mode="after")` on `ProxyConfig` raises `ValidationError` at config load with a single message that names every collision group together — `Duplicate upstream prefixes detected: prefix 'foo' used by upstreams: ['serverA', 'serverB']` — so both the upstream dict keys (what the user edited) and the colliding prefix value (what collides) are visible without re-reading the file. **Behavior change:** configs that used to load with silent partial drops now fail at startup. Hot-reload (`ProxyConfigLoader.get`) keeps the previous good config on validation failure, so a running proxy stays serving its last known-good upstreams instead of going dark. The `seen_prefixed` dedup in `ProxyManager._connect_server` is retained as defense-in-depth (covers `model_construct()` and any future config source that bypasses validation). The empty-prefix case (single upstream with `prefix=""`) is tracked separately as #266.

### Added

- **Tool name overflow check against the 64-char MCP limit** (#261) — clients (Claude Code, Antigravity, the Anthropic SDK) compose a proxied tool name as `mcp__<client-server>__<prefix>__<tool>` and silently drop any tool whose composed name exceeds the spec's `^[a-zA-Z0-9_-]{1,64}$` regex. Previously a single overflowing tool from an otherwise-healthy upstream just disappeared from the client's catalogue with no signal — surfaced in production after registering LangChain's `query_docs_filesystem_docs_by_lang_chain` (40 chars) under a 14-char prefix and watching that one tool go missing. Now there are three layers of enforcement: (1) `mms add` rejects prefixes that guarantee overflow even with a 1-char tool name (>42 chars for the default 12-char client server name) and warns above the soft threshold (>21 chars) with both fix paths surfaced (shorten `--prefix`, or register STM as `mms` to gain 9 bytes of budget); (2) `ProxyManager._connect_server` now per-tool checks the composed length against the spec limit and skips offending tools at boot — better one missing tool than the whole upstream — emitting a `WARNING` log naming the tool, the composed length, and the suggested fix; (3) `mms health --names` re-runs the boot-time check on demand so a user diagnosing "one tool from server X is missing" can answer it without spinning STM up. The arithmetic lives in `memtomem_stm.proxy.tool_name_budget` and assumes Claude Code's stricter `mcp__…__…__…` template (3 × `__`) so any false-positives are conservative — clients using a leaner format would never reject a tool we cleared. The default client server name (`memtomem-stm`) can be overridden with `MMS_CLIENT_SERVER_NAME` for users who registered STM under a custom (typically shorter) name.
- **README registration example now uses `mms` instead of `memtomem-stm`** (#261, follow-up to #260) — `mms` (3 chars) saves 9 bytes of overhead vs `memtomem-stm` (12 chars) when the client composes proxied tool names, leaving room for upstreams with long tool names. Both names continue to work; the rationale is documented inline so users can keep their existing `memtomem-stm` registration if preferred.

### Fixed

- **`TestAutoIndexStartupWarning` no longer flakes under full-suite event-loop pressure** (#264) — `test_no_warning_when_compression_none` and its sibling `test_warns_compression_without_auto_index` wrap `await mgr.start()` in `try/except Exception` because the test only cares about the *warning* assertion that follows; the `echo` upstream is expected to fail the JSON-RPC handshake. But the MCP SDK's stdio reader can surface that handshake failure as `asyncio.CancelledError` (a `BaseException`, not an `Exception`), so the cancellation leaked past the catch and the test failed under enough total async test mass to push timing across a threshold (~50% locally on PR #263 which added 23 tests; not reproducible in isolation). Catch widened to `(Exception, asyncio.CancelledError)` with a comment naming the SDK cancellation path so a future reader doesn't narrow it back. No production code touched.

- **All three console scripts (`memtomem-stm`, `memtomem-stm-proxy`, `mms`) now boot the MCP stdio server when invoked bare with a piped stdin** (#260) — previously only `memtomem-stm` worked as an MCP-server registration target because it pointed straight at `server.main`, while `memtomem-stm-proxy` and `mms` resolved to the Click group whose bare invocation printed help and exited 2. An MCP client config like `{"command": "mms"}` therefore failed with `: calling "initialize": EOF` even though the package documentation calls these names interchangeable. The `cli` Click group now uses `invoke_without_command=True` and dispatches based on `sys.stdin.isatty()`: a TTY still prints the help text (now exit 0, matching Click's default `get_help` flow), and a non-TTY (the MCP-client stdio case, CliRunner, pipes) lazy-imports `memtomem_stm.server.main` and runs it. All three `[project.scripts]` entry points in `pyproject.toml` now resolve to `memtomem_stm.cli.proxy:cli`, so registering any of them in an MCP client's config works identically — closing the parity gap that surprised first-time Antigravity adopters.

## [0.1.19] — 2026-04-26

### Added

- **`stm_surfacing_stats` now reports per-tool skip reasons, outcomes, and cache hit ratio** (#256 — Phase 1 of the surfacing observability + UX RFC) — every reject path through the surfacing pipeline now increments an in-memory counter that an operator can read from `stm_surfacing_stats`. Previously every `RelevanceGate` reject (5 sub-reasons), engine-level skip (4: `disabled`, `response_too_short`, `circuit_open`, `no_query`), and post-search no-result path (4: `no_results_score`, `no_results_dedup`, `no_results_invalidated`, `no_results_empty_cache`) logged at `DEBUG` and disappeared — an operator who noticed "surfacing feels quiet" had no quantitative path from observation to root cause without grepping logs and reconstructing. Three new sections (`Skip reasons`, `Outcomes`, `Cache`) appear after the existing DB-backed stats output, aggregated per tool plus a `__total__` row, sorted descending by count so the dominant skip lands first. Counters live in a new `SurfacingObservability` class (`src/memtomem_stm/surfacing/observability.py`), wired into `SurfacingEngine` and `RelevanceGate` via a keyword-only `observability=` parameter that defaults to `None` for embedding callers and existing test fixtures. State is in-memory only — counters reset on process restart, mirroring the in-process aggregate shape of `stm_compression_stats` / `stm_progressive_stats`. The new sections are suppressed entirely when no surfacing call has been recorded, so the existing output stays byte-for-byte for zero-traffic deployments and scripted callers parsing the legacy fields keep working unchanged. Each `surface()` invocation records exactly one skip OR one outcome (no double-counting); cache hit/miss is incremented separately on every cache lookup independent of what the lookup ultimately renders. The full decision tree and the wait-for-signal Phases 2–5 (auto-tune saturation warning, top-1-preserving truncation, implicit feedback, operator CLI / hints forward / format A/B) are documented in a private design note.

### Internal

- **Phase 1 observability test coverage closed for three remaining reject paths** (#257) — `TestSurfacingEngineObservability` now pins `no_query` (`engine.py:170`), `no_results_dedup` (`engine.py:499`), and `no_results_invalidated` (`engine.py:350`) integration tests, so the 13 SkipReason + 4 Outcome + cache hit/miss matrix from the RFC §Resolution order is exhaustively covered across `test_surfacing_observability.py` (counter contract), `test_relevance_gate.py` (5 gate paths), and `test_surfacing_engine.py` (8 engine paths + 4 outcomes + cache). The `no_query` test overrides `min_query_tokens` explicitly rather than relying on the default value, so a future default change cannot silently push the test onto a different path.

## [0.1.18] — 2026-04-25

### Added

- **`error_message` column on `proxy_metrics.db`** (#254, closes #253) — every error row now persists the failing source's text alongside `error_category` / `error_code`, capped at 500 chars. Populated at all six exception-driven capture sites in `ProxyManager.call_tool` (PROGRAMMING / PROTOCOL / TRANSPORT / TIMEOUT / LOCK_TIMEOUT / INTERNAL_ERROR) plus the upstream `result.isError=True` site (UPSTREAM_ERROR uses the upstream's text payload directly, not a Python exception). Closes the asymmetry where `index_error` / `extract_error` / `surface_error` already stored TEXT but the upstream/protocol/transport/timeout categories did not — post-mortem inspection of the DB can now distinguish *why* a call failed (e.g. JSON-RPC `-32602` "Invalid params: page_path" vs. an upstream tool returning a slug-not-found message) without re-running it. Helper `format_error_message_from_exc(exc)` (in `proxy/metrics.py`) keeps the truncation pattern in one place; UPSTREAM_ERROR uses `original_text[:MAX_ERROR_MESSAGE_CHARS]` inline. Migration is idempotent — existing `~/.memtomem/proxy_metrics.db` files migrate transparently on next start, no operator action required. Operator-visible only; no surfacing change in MCP tool responses (the same text already reached the caller via `ToolError(original_text)` for UPSTREAM_ERROR or via re-raised exception for the others).

### Fixed

- **Per-tool `ToolSurfacingConfig.min_score` now takes precedence over the auto-tuner** (#247) — `surfacing.context_tools.<name>.min_score` was silently ignored whenever `auto_tune_enabled=true` (the default), because the engine consulted `AutoTuner.get_effective_min_score(tool)` first and that path only knew about the global `self._config.min_score` or a learned `_adjustments[tool]`, never the per-tool override. An operator who pinned `min_score=0.1` on a noisy tool saw the filter continue to fire at the 0.02 global default (or whatever the tuner had moved to inside `[0.005, 0.05]`). Precedence is now explicit — highest wins: (1) per-tool override, (2) auto-tuned value, (3) global default — and when a per-tool override is set the tuner's `maybe_adjust` is skipped for that tool so it does not learn a value that will never be applied. The same fix changes the truthy check (`tool_cfg.min_score`) to `is not None` on the auto-tune-disabled path, so an explicit `min_score=0.0` override is honored instead of falling through to the global default. New `TestPerToolMinScoreOverride` in `tests/test_surfacing_engine.py` pins all three precedence cases.
- **`mms list` / `mms health` distinguish missing config from empty config** (#250, closes #221) — both commands previously printed the same `"No upstream servers configured."` message whether the config file didn't exist (user pointing at a wrong `--config` path) or existed but had `upstream_servers: {}` — leaving troubleshooters with no signal which case they were in. They now mirror `mms status`'s text branch — `"Config not found: <resolved>"` plus a `mms add` (or `mms init`) hint — when the file is missing, and keep the existing empty-state message for present-but-empty configs. `mms health --json` likewise switches from the ambiguous `{"servers": {}}` shape to `{"error": "config_not_found", "path": "..."}` for missing-config, matching `status --json` / `list --json` (the latter was already correct since #220 — `health --json` had been overlooked). `status` was untouched — already handled this correctly and is the pattern this PR mirrors.
- **`mms health` no longer pollutes stderr with MCP SDK tracebacks; `error` field shows the real cause** (#251) — two compounding gaps in every probe path (`health`, `add --validate`, `init`'s import flow, `--from-clients`). The MCP stdio SDK calls `logger.exception("Failed to parse JSONRPC message from server")` on every non-JSON line an upstream emits, so an `echo`-typed entry (or any process that exits before speaking JSON-RPC) used to dump multi-line pydantic `ValidationError` tracebacks per line — corrupting downstream `jq` / `json.loads` consumers of `health --json`, and adding noise even with stderr separated. A `contextmanager` (`_silenced_mcp_sdk_logs`) scopes the silence to the probe and restores the prior log level on exit, so the runtime proxy's own diagnostic logging is untouched. Separately, probe failures bubble out of anyio's `TaskGroup` as an `ExceptionGroup`, so `str(exc)` returned the wrapper string `"unhandled errors in a TaskGroup (1 sub-exception)"` — the actual cause (`"Connection closed"`, `"Invalid JSON: …"`) sat at `exc.exceptions[0]`. New `_root_cause_message` walks `BaseExceptionGroup` recursively (with a cycle guard, falling back to the type name on empty `str()`) and surfaces the leaf in the `error` field. Catch surface stays at `except Exception` — `ExceptionGroup` is already an `Exception` subclass so the unwrap reaches it without expanding to `BaseException` (which would swallow `CancelledError` / `KeyboardInterrupt` from a probe).
- **`mms list` TRANSPORT column widened to fit `streamable_http`** (#252) — the column was sized at `<12` chars, but `streamable_http` is 15 chars, so HTTP-typed upstream rows pushed the COMPRESSION and COMMAND/URL columns three chars left of the header. `<16` fits every value the `--transport` Choice accepts (`stdio`, `sse`, `streamable_http`) with at least one space of padding. Regression test pins `header.index("COMPRESSION") == row.index("auto")` for a `streamable_http` row.

### Docs

- **`docs/configuration.md` surfaces `connect_timeout_seconds` and three v0.1.12 timeout fields** (#248, #249) — two consecutive doc-drift fixes against `docs/configuration.md` for fields that shipped without reference-doc entries: (1) `proxy.upstream_servers.<name>.connect_timeout_seconds` (the per-server upstream connect/handshake budget introduced alongside #206/#207/#210), and (2) the v0.1.12 timeout trio (`call_timeout_seconds`, `overall_deadline_seconds`, `compression.llm.llm_timeout_seconds`). Each entry pins the default, the unit, and the failure mode (`ErrorCategory.TIMEOUT` recorded in `proxy_metrics`). Both follow the audit pattern from #237 — CHANGELOG-field-grep then example-block verify — and add a `tests/test_docs_sync.py` regression test pinning the field name to its source-of-truth (config schema or CHANGELOG entry) so the same omission can't silently reappear.

## [0.1.17] — 2026-04-24

### Added

- **`mms prune` + `mms init --prune-originals` collapse dual-registration** (#241) — `mms init --mcp claude` (and `mms add --import` without `--prune`) intentionally leaves source-client registrations in place, so upstreams end up registered both directly in the source client and through STM. Tool calls bypass STM's compression, caching, and LTM surfacing whenever the direct path is taken. Two opt-in entry points now collapse the dual path, both built on the existing `_handle_source_prune` / `_prune_imported_candidates` pipeline from #226: (1) `mms prune [NAMES...] [--all] [--yes] [--dry-run]` is a standalone post-hoc pruner — refuses to run without explicit scope (`--all` or `NAMES`), aborts on unknown names before any writes, requires `--yes` on non-TTY, exits non-zero with a per-row manual-command fallback on partial failures; (2) `mms init --prune-originals` is the opt-in flag for scripted onboarding, with a single y/N prompt (default No) on TTY. Non-TTY without the flag preserves the #203 hint-only default (regression-guarded). `_find_dual_registered` matches on name **plus** `_server_signature` (mirroring `_add_from_clients` dedup in the opposite direction); a source-client entry sharing a name with an STM upstream but wired to a different command / URL is rejected with a "divergent identity" error rather than clobbered. The preview surfaces each source entry's command or URL via `_format_candidate_detail` so users can verify what will be removed before consenting. STM's own `stm_proxy.json` is never touched; only source-client files change. `mms init` remains bootstrap-only — the new flag adds a post-save step, not a re-entry into the wizard.

### Internal

- **`init_langfuse` drops three `type: ignore[union-attr]` via walrus** (#239) — `init_langfuse` takes `config: object` (duck-typed so any settings source can be passed), so mypy can't prove `config.public_key` / `.secret_key` / `.host` exist after a `getattr(config, name, "")` truthy check — the check narrows a local, not the attribute on `config`. Folded each guard-plus-usage pair into a single walrus assignment (`if public_key := getattr(config, "public_key", ""):`) so the checked value is also the one assigned, dropping all three `# type: ignore[union-attr]` suppressions. No runtime behavior change: each attribute is read exactly once, kwargs contains the same keys for the same inputs, and falsy-skip semantics ("" / None / missing) are preserved. Keeps the `config: object` duck-typing contract — no import of a concrete `LangfuseConfig` type, no `isinstance` narrowing branch.

### Docs

- **`docs/cli.md` catches up v0.1.9–v0.1.16 reference drift** (#237) — the v0.1.8 docs audit closed before v0.1.9 shipped; eight point releases later four user-facing changes were live in CHANGELOG but had never been mirrored into the per-feature reference docs. Synced: v0.1.12 #213 `stm_progressive_stats` brings the observability-tool count 6 → 7 (`docs/configuration.md` prose + `tests/test_server_tools.py` comment); v0.1.14 #227 `mms add --import --prune` flag documented (`docs/cli.md` options table + paragraph + example); v0.1.15 #231 proxied tool `annotations.title` `[server]` tagging explained (`docs/cli.md` §MCP Tools); v0.1.16 #234 `LangfuseConfig` fail-fast on missing `[langfuse]` extra surfaced (`docs/configuration.md` §Langfuse). No code changes — the sibling test-comment fix updates a stale literal next to the correct `_OBSERVABILITY_TOOLS` set.
- **`CONTRIBUTING.md` pytest command matches CI + `docs/cli.md` flags macOS-only Claude Desktop discovery** (#238) — two small doc drifts fixed together with regression tests pinned to the respective sources of truth, so they can't silently reappear. CONTRIBUTING previously quoted `pytest -m "not ollama"` while CI's `test` job runs `pytest -m "not ollama and not bench_qa_meta and not bench_qa_llm_judge"` — new contributors hit the `bench_qa_meta` self-tests (intentional failures per marker design) and `bench_qa_llm_judge` scenarios (require `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`), both looking like real regressions. `docs/cli.md` described the `mms add --import` Claude Desktop scan as "(OS-appropriate)" — but the discovery helper `_desktop_config_path()` is macOS-only (v0.1.13's #219 only fixed the paste hints, not discovery); Linux/Windows callers silently saw zero Desktop candidates. New `tests/test_docs_sync.py::test_contributing_pytest_command_matches_ci` extracts the CI filter with a regex and asserts CONTRIBUTING quotes it; `test_cli_docs_flag_desktop_discovery_is_macos_only` checks the helper remains macOS-only and if so requires `docs/cli.md` to keep a `macOS[- ]only` caveat.
- **`docs/cli.md` `list` subcommand section added to fix broken #list anchor** (#240) — L74 referenced `` [`list`](#list) `` from the `init` description but no matching `### list` heading existed, only a `mms list` example inside the shared Examples block. Added a `### list` section between `### add` and `### Examples`, matching the `register` / `health` pattern: Usage block plus a one-paragraph description covering read-only behavior, `--json` output shape, and the `config_not_found` JSON branch scripting callers can key off. Scope is limited to the one broken anchor surfaced by an internal link audit (12 tracked `.md` files scanned; this was the sole finding).

## [0.1.16] — 2026-04-22

### Fixed

- **`LangfuseConfig.enabled=true` now fails fast when the `langfuse` package is not installed** (#234, closes #233) — `LangfuseConfig` already rejects `enabled=true` without `public_key` / `secret_key` at config-load time via `_require_keys_when_enabled`. The parallel environment check was missing: a user who had all three fields set but didn't install the `[langfuse]` extra (e.g. after `uv tool install --reinstall memtomem-stm` dropped the extras) hit a silent `except ImportError: pass` branch in `server.py`, so the proxy started cleanly but produced no traces and surfaced no warning. A second `@model_validator(mode="after")` now probes `importlib.util.find_spec("langfuse")` whenever `enabled=true` and raises `ValueError` with an install hint (`uv tool install --reinstall 'memtomem-stm[langfuse]'` or `pip install 'memtomem-stm[langfuse]'`). Symmetric with the existing key-requirement validator — schema and environment are both checked at load time instead of one failing loud and the other failing silent. No behavior change for users with `enabled=false` (the new validator short-circuits before probing), or for users who already have the extra installed.

## [0.1.15] — 2026-04-22

### Changed

- **Proxied tool `annotations.title` is tagged with its source server** (#231) — MCP clients such as Claude Code's `/mcp` picker display `annotations.title` in place of the tool `name` when it is set. Upstream servers that populate `title` (e.g. Playwright's "Close browser") previously appeared unattributed in the picker, while servers that left it blank fell back to the prefixed `name` (e.g. `Context7__resolve-library-id`) — the same STM-hosted tool looked attributed or unattributed depending purely on whether the upstream author set `title`. The proxy now copy-on-writes `annotations.title` to `"[{server}] {original title}"` (e.g. `"[playwright] Close browser"`) so the source server is always visible in the picker. Invocation `name` (`playwright__browser_close`), input schema, description, and all other annotation hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) are unchanged — this is a display-layer change only, with no effect on how agents call the tool. When upstream `title` is absent/empty or annotations are `None`, the original value is returned unchanged (clients fall back to the already-prefixed `name`, preserving attribution).

## [0.1.14] — 2026-04-22

### Added

- **`mms add --import --prune` + interactive TTY confirm prompt** (#227, closes #226) — after a successful import, prune the direct registration from each source MCP client so tools are reachable via STM only. `--prune` runs unconditionally (scripted callers); without the flag, a TTY prompt (default **No**) lists the exact `(name, source)` pairs before writing. Non-TTY callers without `--prune` keep the existing #203 hint-only behavior — no silent auto-prune. Writer surface: `claude mcp remove <name> -s <scope>` for Claude Code user/local/project scopes, atomic JSON rewrite (`atomic_write_text`) for Claude Desktop. Prune failures are non-fatal: the import stays, a per-entry warning surfaces the error, and the exact manual command from `_source_removal_hint` is printed. `duplicate_in` sources (a candidate registered in more than one client) are pruned from every source, not just the primary. `--prune` without `--from-clients` is a `UsageError` rather than a silent no-op.

### Changed

- **Proxied tools now advertise before STM utility tools in `tools/list`** (#229, #228 phase 1) — STM utility tools register at module import (via `@mcp.tool()` / `@_obs_tool`); proxied tools register later, inside `app_lifespan`. FastMCP's insertion-ordered `_tool_manager._tools` previously yielded STM utility tools first, pushing the domain tools users actually reach for (`fs__…`, `gh__…`, `langchain__…`, etc.) to the bottom of pickers that preserve server order (Claude Code `/mcp`). After proxied registration, `_move_stm_tools_to_end` pops and reinserts each STM utility entry so proxied tools lead the advertise list. Missing entries (obs tools hidden by `MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=false`) are skipped safely. Tool set, names, schemas, annotations, and the flag semantics are unchanged; only the order flips. Phases 2 (flag default flip) and 3 (mem-do-style grouping) from #228 remain open.

### Fixed

- **`_detect_install_type` registers the `memtomem-stm` server entrypoint, not the `mms` click group** (#225) — the dev-checkout / user-project branch emitted `uv run --directory <root> mms`, but `mms` is the click CLI group (`memtomem_stm.cli.proxy:cli`): invoked with no subcommand it printed help and exited 0, closing the MCP stdio pipe before `initialize` and the client reported "Failed to reconnect to memtomem-stm". Both branches now land on the actual server entrypoint (`memtomem_stm.server:main`). `mms init` / `mms register` now produce a working config in source-checkout and `uv add memtomem-stm` project setups out of the box; prior broken configs need to be re-run through `mms register` (or hand-edited) to pick up the fix.

## [0.1.13] — 2026-04-21

### Added

- **`mms init` auto-registers with Claude Code + new `mms register` command** (#216) — `mms init` now ends with a 3-way MCP registration prompt (Claude Code auto-register / emit `.mcp.json` snippet / skip), mirroring parent `mm init`. The new `mms register` command re-runs the same prompt post-init without re-entering `init` (preserves the bootstrap-only invariant). Install-type detection picks between `uv run --directory <root> mms` (source checkout / `uv add memtomem-stm` project) and bare `memtomem-stm` (global install).
- **`--mcp claude|json|skip` flag on `mms init` / `mms register`** (#217) — pre-answers the 3-way registration prompt for scripted / CI callers, matching parent `mm init --mcp` shape. Fixes a regression from #216 where piped-stdin callers who didn't feed an extra line hit `click.Abort`. `--mcp claude` on an existing registration defaults to 'keep' (non-destructive, no prompt).
- **`mms --version` flag** (#220) — idiomatic Click entry point alongside the existing `mms version` subcommand (kept for backwards compatibility). Both paths emit the same `memtomem-stm X.Y.Z` line, so scripts that grep the version string don't care which they invoke.
- **`mms list --json`** (#220) — scriptable JSON output for the server list, mirroring the shape of `mms status --json` (`{config_path, servers}`; missing config returns `{error: "config_not_found", path}`). Closes the parity gap where `status` and `health` already supported `--json` but `list` required parsing the text table.

### Changed

- **`_detect_install_type` now does a `tomllib` parse + PEP 508 name extraction** (#218) — replaces the earlier `'"memtomem-stm' in content` prefix match, which would have false-positived on neighbor packages like `memtomem-stm-bundle` or on unrelated comments mentioning the name. Behavior unchanged for the three shipped happy paths; hardening for edge cases before the first incident.
- **`mms health --json` pretty-prints (indent=2, ensure_ascii=False)** (#222) — matches `mms status --json` and `mms list --json`. Previously emitted compact one-liners, leaving `health` as the odd one out when piping multiple `--json` commands through the same formatter. Shape unchanged; parsers that ignore whitespace are unaffected.

### Fixed

- **OS-appropriate Claude Desktop config path in `mms init` / `mms register` paste hints** (#219) — previously hardcoded the macOS path (`~/Library/Application Support/Claude/claude_desktop_config.json`) for all platforms. Now routes on `sys.platform`: Linux → `~/.config/Claude/claude_desktop_config.json`, Windows → `%APPDATA%\Claude\claude_desktop_config.json`. Cursor / Windsurf / Gemini targets are unchanged (cross-platform by design).

## [0.1.12] — 2026-04-20

### Added

- **`stm_progressive_stats` MCP tool + `progressive_reads` telemetry table** (#213, closes #204 PR #2) — every progressive initial chunk and every `stm_proxy_read_more` follow-up persists one row (`key, trace_id, server, tool, offset, chars, served_to, total_chars, created_at`) in `~/.memtomem/stm_feedback.db`. Aggregates surface as total reads, distinct responses, follow-up rate, avg chars served, avg total chars, avg coverage, and a per-tool breakdown — parity with `stm_compression_stats` / `stm_surfacing_stats`. Writes are fire-and-forget (tracker swallows exceptions) so telemetry outages cannot affect response delivery. Past-end `read_more` calls that return the `"(no more content)"` sentinel are deliberately skipped so they don't inflate follow-up rate. Opt out via `proxy.progressive_reads.enabled=false`. Unblocks stratified analysis of nudge strength vs. follow-up rate across compression strategies.
- **`trace_id` threaded through progressive delivery** (#205, closes #204 PR #1) — `_apply_progressive` / `ProgressiveResponse` / `stm_proxy_read_more` now carry the originating call's `trace_id`, so the follow-up span is filterable in Langfuse as a cohort with the initial `proxy_call` turn. The correlation is metadata-tag based (both spans carry the same `trace_id` attribute) rather than trace-tree merging — the two MCP turns run in separate OTel contexts, so `proxy_call_read_more` stays a root span. Closes the one call-pipeline path that Langfuse could not correlate to its originating call.
- **Upstream `call_timeout_seconds` + `overall_deadline_seconds` for proxy calls** (#206) — every upstream MCP tool invocation is now wrapped in a configurable per-call timeout, and the outer compression/surfacing pipeline honors a total-call deadline so a slow upstream cannot hang the agent past the budget. Timeouts are recorded as `ErrorCategory.TIMEOUT` in `proxy_metrics`. Defaults err on the lenient side so existing deployments don't regress; tighten per-upstream as you dial in.
- **Timeout-bound LLM compression stage** (#207, #210) — the `LLM_SUMMARY` compressor now respects `compression.llm.llm_timeout_seconds` (default 60s). A slow or hung LLM endpoint would previously freeze the pipeline *after* the upstream had already responded — outside the upstream `call_timeout_seconds` introduced in #206. On timeout the compressor falls back to `TruncateCompressor`, matching the existing LLM failure modes (privacy / circuit breaker / llm_error).
- **Exception barrier around `mcp.run()`** (#209 Part A, #212) — wraps the top-level FastMCP event loop so an unhandled exception in a tool handler or transport callback logs + exits cleanly instead of leaving the stdio subprocess in a half-dead state. The earlier failure mode (connection reset, broken pipe on shutdown) is now a loud terminal log with a traceback. Part B (periodic ping) remains wait-for-signal.
- **`MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=false` hides STM's observability MCP tools** (#201) — set the env var to drop the seven operator-facing tools (`stm_proxy_stats`, `stm_proxy_health`, `stm_proxy_cache_clear`, `stm_surfacing_stats`, `stm_compression_stats`, `stm_progressive_stats`, `stm_tuning_recommendations`) from the MCP `tools/list` surface, reducing upfront schema tokens on eager-loading MCP clients (e.g. OpenAI Codex CLI) that don't lazy-load tool schemas the way Claude Code does. The hidden tools remain importable as Python functions for tests and internal callers, but are not registered with the MCP server while hidden. The four model-facing tools (`stm_proxy_read_more`, `stm_proxy_select_chunks`, `stm_surfacing_feedback`, `stm_compression_feedback`) stay advertised regardless. Default `true` preserves existing behavior — opt in only if your client eager-loads. Env var only in this release; matching `STMConfig.advertise_observability_tools` field is present for type-checking but JSON-file configuration would require a registration refactor and is deferred until there's demand.
- **`mms add --from-clients` (alias `--import`) bulk-imports from MCP clients post-init** (#200) — reuses init's discovery + TUI flow so additional servers added to Claude Desktop / Code / project `.mcp.json` after initial setup can be pulled in interactively, without editing JSON by hand or calling `mms add` once per server. Filters candidates two ways before prompting: by name (skips `foo` if a server named `foo` already exists) and by `(transport, command, args)` / `(transport, url)` signature (skips duplicates registered under a different name). When all discovered servers are already registered, exits cleanly with a no-op message instead of an empty selection screen. `--prefix` is suggested from the upstream name and de-duped against prefixes already in the config. Incompatible with `NAME` / `--prefix` / `--command` / `--args` / `--url` / `--env` — those are for the single-server manual path; passing both raises a usage error rather than silently ignoring one. Works with `--validate` and `--timeout` to probe only the selected subset.

### Changed

- **Bounded lock acquisition helper** (#208, #211) — internal refactor of `ProxyManager`'s async locks (selective compressor, LLM compressor, extractor) behind a `bounded_lock()` helper with a configurable `lock_timeout_seconds` (default 30s). Timeout raises `LockTimeoutError` → recorded as `ErrorCategory.LOCK_TIMEOUT` in `proxy_metrics`, distinct from upstream `TIMEOUT` (a stuck lock indicates an internal bug, not a slow dependency). No external API change; deployments that never saw a lock-holding bug see no difference.

### Fixed

- **`mms add --import` dual-registration warning** (#202, #203) — when a candidate is already registered under a different name via the `(transport, command, args)` / `(transport, url)` signature check, the import now emits a clear WARNING naming both entries rather than silently skipping. Read-only w.r.t. source-client config (STM discovery never writes back); the warning is a hint for the operator to prune manually if desired.

## [0.1.11] — 2026-04-20

### Added

- **`stm_surfacing_stats` MCP tool enriched with parity to `stm_compression_stats`** (#198, closes #197) — output now includes `events_total`, `distinct_tools`, `date_range`, per-tool breakdown (events + average memory count, sorted descending), `rating_distribution`, `total_feedback`, helpfulness percentage, and a DESC-ordered `recent` tail with 80-character query previews. New optional inputs `since` (ISO-8601) and `limit` (default 10) restrict the window. Empty-DB / out-of-range filters return zeros with all collections present, so callers don't branch on shape. Malformed `since` is rejected with a clean error rather than raising. Closes the long-standing observability gap where surfacing analytics required raw SQL against `~/.memtomem/stm_feedback.db` while compression already had an aggregate tool.

## [0.1.10] — 2026-04-20

### Added

- **`mms init` imports MCP servers from existing clients** (#194) — scans `./.mcp.json`, `~/.claude.json` (user + per-project scope), and Claude Desktop's macOS config, then offers a TUI multi-select (Enter toggles, scroll to Confirm; ↑↓ / j/k / Ctrl+N/P all supported). For each pick the user only confirms a prefix — transport/command/args/url/env are imported as-is. Self-reference filter blocks `mms` / `memtomem-stm` / `memtomem` / `memtomem-server` entries (including `uvx --from memtomem …` shape) so users can't accidentally proxy STM through itself or double-register the LTM companion. Dangerous env keys (`LD_PRELOAD`, `NODE_OPTIONS`, etc.) are stripped during import, matching `mms add --env` policy. Non-TTY / `MMS_NO_TUI=1` / piped stdin fall back to a comma-number prompt so CI and scripted installs still work. Adds `questionary>=2.0` runtime dep.
- **`mms init` surfaces `--config` management hints on non-default paths** (#195) — after saving to a path other than `~/.memtomem/stm_proxy.json`, the output now prints `mms list --config <path>` / `mms health --config <path>` so subsequent management commands don't silently read the empty default config. Reported during dogfooding with throwaway `/tmp/*.json` test paths.

## [0.1.9] — 2026-04-19

### Added

- **Background auto-indexing** (F4) — `auto_index.background` (default `false`). When set `true`, Stage 4 INDEX runs via `asyncio.create_task` off the request path; the agent receives a `[Indexing…] · scheduled` placeholder footer immediately while indexing proceeds in the background. Trade-off: read-your-own-writes consistency is no longer guaranteed until the task completes — opt in only if agents tolerate the gap. Metrics row records `index_ok IS NULL` / `index_error IS NULL` / `chunks_indexed = 0` (tri-state matching background extraction); dashboards filter background rows with `WHERE index_ok IS NULL`. Default `false` preserves the synchronous contract for every existing deployment.
- **`PROGRESSIVE_FOOTER_TOKEN` — canonical split token for progressive chunks** (issue #160). Exported from `memtomem_stm.proxy.progressive` as the exact prefix (`"\n---\n[progressive: chars="`) that agents stitching sequential `stm_proxy_read_more` responses should split on, instead of the weaker `"\n---\n"`. The `[progressive: chars=` suffix is a sentinel that does not appear in natural prose; splitting on the three-char delimiter alone silently drops bytes when content contains markdown horizontal rules, YAML frontmatter fences, or other `---` sequences. Non-breaking: the footer wire format is unchanged. Regression tests cover markdown HR, YAML frontmatter, `\n---\n[` lookalike brackets, and content that ends in `\n---\n` immediately before the footer; an additional test pins the exact legacy failure mode so a future refactor cannot silently regress to `split("\n---\n")[0]`. Agent-side contract documented in `docs/pipeline.md` § Stage 3.
- **CLI: `mms version` + `mms status --json`** (#152) — dedicated version subcommand and scriptable JSON status output for tooling / CI.
- **CLI: `mms health`** (#155) — per-upstream MCP connectivity checks with actionable diagnostics.
- **CLI: `mms init` + `mms add --validate`** (#157) — first-time setup workflow (scaffold config, validate upstream on add).
- **CLI: colorized output** with `NO_COLOR` honored (#158).
- **INDEX / EXTRACT pipeline outcome metrics** (#159) — per-call success/failure surfaced alongside existing CLEAN/COMPRESS/SURFACE columns.
- **Optional deterministic `trace_id` on `call_tool`** (#173) — opt-in kwarg for reproducible traces (bench harnesses, golden tests).
- **Parent LTM hints forwarded to operator observability** (#191) — upstream hint payload exposed on surfacing spans for diagnostics (operator-only; downstream prepend text unchanged).

### Changed

- **Progressive delivery surfaces memories for users who opt in via `injection_mode`** (F6). The default `injection_mode` stays `prepend`, which **continues to bypass surfacing on progressive** (upgrading is a no-op for default deployments). Operators who set `injection_mode` to `append` or `section` now get Stage 3 (SURFACE) on progressive responses; `prepend` would shift `stm_proxy_read_more` offsets and stays skipped with a one-time WARNING. See `docs/pipeline.md` § Stage 3 and `tests/test_progressive.py::TestProgressiveContentIntegrity::test_concat_invariant_under_surfacing` for the empirical safety proof.
- `CallMetrics.surfacing_on_progressive_ok` / `surface_error` (schema-provisioned by v0.1.8) now populate on the progressive path: `True`/`False` when surfacing ran, `None` when skipped (non-progressive call, no engine, or `prepend` mode).

### Fixed

- **`metrics_store` read-path defensive lock** (#166) — three read methods wrap the write-path lock so a future move to `run_in_executor` cannot silently introduce torn reads.
- **CLI: reject non-dict JSON configs** with a clean error (#156); **duplicate prefix warning** now clearly states the operation proceeds (#154).
- **Notebook 05** — correct `mms add` invocation (#184), echo fixture refs, notebook 00 count (#181); **notebook builder reconciled** with post-commit direct edits from #150 (#182).
- **README CI pytest filter** aligned with workflow (#185); **pipeline / custom-integration** line references refreshed (#179); **bench trace prefix link** in `operations.md` (#183).

### Testing

- **1465 tests** (up from 1364).
- **`bench_qa` LLM-behavior harness** (#168-#178) — 10 scenarios (S1-S10) covering happy paths, fallback ladder (S1/S6/S8), progressive round-trip, selective TOC demotion (S7), surfacing recall@k smoke (S10), 40-turn chat skeleton (S5); deterministic `trace_id` two-run gate; LLM-as-judge advisory scoring (opt-in, `gpt-4.1-nano` default); self-test probes; CI advisory job with frozen JSON/Markdown reports. See `tests/bench/bench_qa/README.md` and `docs/bench_qa.md`.
- **Contract test for empty-structured JSON** from upstream (#190) — alpha-upstream loose pin; stable invariants asserted, new fields read via `data.get()`.

### Docs

- **README rewrite** — user-benefits framing + improved CLI help text (#153).
- **Alpha banner** above tagline (#188).
- **Docs restructure** — WIP/internal guides moved to private `memtomem-docs` repo to minimize beginner barrier (#186).
- **Notebooks slimmed to `01_quickstart` only** — 00 + 02-05 moved to private repo (#187).
- **`bench_qa` reference + scenario-adding guide** (#180).

### Internal

- **Remove unused `SelectiveCompressor` import** (#163).
- **Ignore local `.env` + `.mcp.json`** (#192).

## [0.1.8] — 2026-04-16

### Added

- **`MEMTOMEM_STM_LOG_LEVEL` env var** (#149) — proxy-wide log level control documented end-to-end.
- **`max_upstream_chars` OOM guard** (#118) — reject upstream text exceeding the configured cap before compression.
- **BM25 multilingual tokenizer** (#94) — Cyrillic, Arabic, Devanagari, Thai added alongside Latin/CJK.
- **Compression feedback lifecycle** — `stm_surfacing_feedback` invalidates cache on `not_relevant` / `already_known` (#148).

### Changed

- **Centralised SQLite PRAGMA tuning** (#96) across all long-lived stores (shared helper).
- **SurfacingCache → insertion-ordered FIFO eviction** (#95), matching `_boosted_event_ids` pattern.
- **Config precedence honoured end-to-end: env > file > defaults** (#106 / #116).
- **Constants refactored to module-level `_UPPER_SNAKE_CASE`** (#87); hot-path regex hoisted to module level (#112); `atomic_write_text` centralised (#121).

### Fixed

- **Concurrency / lifecycle audit** (15 PRs) — init-failure SQLite connection cleanup (#127, #141), config hot-reload mtime preservation on parse failure (#128), reconnect `conn_stack` unwind (#130), lifespan cleanup when init fails before yield (#131), `MCPClient.start()` context unwind (#129), `FeedbackTracker` degrade-not-crash on SQLite failure (#124), boost-guard race in `handle_feedback` (#133), `_surfaced_ids` dedup-claim race (#134), surfacing cache stampede (#137), proxy `call_tool` cache stampede (#139), `_background_tasks` drain loop (#135), `RelevanceGate` burst race (#138), `LLMCompressor.close()` drain of in-flight `compress()` (#140), `_trace_id` cache-key taint (#136), swallow `cache.set` failures to preserve response (#120), reconnect delay ordering validation (#132).
- **Upstream Phase 2 robustness** — tolerate spec-noncompliant `result.content=None` (#114) and `result.text=None` (#119); MCP adapter text-None guard + WAL journal growth cap (#145).
- **Pipeline failure guards (F1/S1)** — auto-index stage failures no longer kill the agent response; untracked `surfacing_id` no longer injected when `record_surfacing` fails; inner handlers now log with `exc_info=True` (#149 cross-link).
- **Config validation** — pydantic `Field` / `Literal` constraints prevent unsafe values (#109); reject empty `api_key` for openai/anthropic at load time (#123); atomic JSON write for `stm_proxy.json` via temp + `os.replace` (#115).
- **Privacy detection** — expanded default credential patterns + email TLD regex (#111).
- **Defensive parsing** — LLM provider response payloads (#126, #67/#80), embedding provider input-order preservation when `index` omitted (#68/#81), numeric parsing of untrusted external input (#66/#79), backward search room for small spans in `_find_boundary` (#69/#82).
- **Memory caps** — `TokenTracker` per-server/tool counters bounded (#70/#83); `_boosted_event_ids` FIFO eviction (#110/#113).
- **MCP client** — `asyncio.TimeoutError` added to transport errors (#52); configurable `session.initialize()` timeout (#53).
- **Metrics** — `INTERNAL_ERROR` row recorded when pipeline raises (#117); demoted expected-fallback warnings away from `exc_info` trace dumps (#102).
- **Surfacing / compressor lifecycle gaps** — consolidated fixes across store and compressor shutdown paths (#143).

### Testing

- **1364 tests** (up from 1033).
- New coverage — `CliRunner` for `cli/proxy.py` (#100), privacy invalid-regex / hot-reload / empty-patterns (#97), `SurfacingEngine` webhook exception / cancel (#98), `MCPClient` reconnect + version negotiation edges (#99), `auto_index` / `extract_and_store` / `format_fact_md` (#101), provider-aware `embedding_base_url` defaults (#54/#86), `RelevanceScorer` hot-reload (#62/#85), `LLMCompressor` singleton + close lifecycle (#61/#84), `CircuitBreaker` `time_until_reset` + backward-compat alias (#39), cleaning-stage injection detection.

### Docs

- **Full docs audit — 11 files + 2 notebooks** (#150) — line references, failure-guard cross-links, log-level documentation across operations / configuration / pipeline / surfacing.
- **Observability verification + custom integration guide** (#149).
- **Compression before/after examples** for strategy docstrings (#23/#125).
- **Drift catch-up** for PRs #54-#65 (#72/#105); auto-tune feedback direction clarified (#57/#104); `OPENAI_API_KEY` requirement documented for OpenAI embedding provider (#56/#103).

## [0.1.7] — 2026-04-13

### Added

- **Phase 2 `StructuredResultParser`** — structured JSON surfacing result format activated end-to-end (scaffolded in v0.1.6 behind `SurfacingConfig.result_format="structured"`).
- **Format negotiation via `mem_do(action="version")`** — surfacing engine negotiates compact vs. structured format with the upstream at start-up based on core server capability.

## [0.1.6] — 2026-04-13

### Observability

- **Langfuse spans for surfacing tools** — `stm_surfacing_feedback`, `stm_surfacing_stats`, and `surfacing_feedback_boost` (access count increment sub-span) are now wrapped in Langfuse observations
- **Upstream trace context propagation** — proxy forwards `_trace_id` as a reserved field in upstream MCP call arguments for end-to-end distributed tracing; `McpClientSearchAdapter` also accepts `trace_id` for LTM calls
- **End-to-end trace_id threading** — `SurfacingEngine.surface()` → `_do_surface()` → `mcp_adapter.search()`/`scratch_list()` now thread `trace_id` from the proxy call through the full surfacing pipeline

### Internal

- **Strategy-based parser for Phase 2** — `_parse_results` refactored into `CompactResultParser` / `StructuredResultParser` strategy classes with `get_parser()` factory; backward-compatible `_parse_results` static method delegates to compact parser. `SurfacingConfig.result_format` field added (`"compact"` default, `"structured"` reserved for Phase 2)
- **Extract `tool_metadata` and `memory_ops` from `manager.py`** — independent logic split into `proxy/tool_metadata.py` (62 LOC) and `proxy/memory_ops.py` (180 LOC); `manager.py` reduced from 1,333 → 1,179 LOC
- **Fix all ruff warnings** — 16 pre-existing lint issues in `tests/` cleaned up (F841, E741, F401)

### Testing

- 1033 automated tests (up from 975), +1 xfail for Phase 2 structured format
- New `test_proxy_manager_lifecycle.py` — 8 tests for start/stop/double-start guard
- New `test_proxy_manager_pipeline.py` — 15 tests for compression, surfacing, indexing, chunks, read_more
- New `test_server_tools.py` — 22 tests for all 10 MCP tool handlers + lifespan
- 7 observability tests for surfacing spans and trace propagation
- 7 parser strategy contract tests + 1 xfail Phase 2 snapshot

### Docs

- New notebook 05 — Observability and Langfuse Tracing (3 layers: MCP tools, SQLite, Langfuse)
- Updated operations.md span table with surfacing tool spans and trace propagation docs
- Updated notebook count in README and notebooks/README (4 → 6)

## [0.1.5] — 2026-04-12

### Critical

- **Fix `mem_search` response parser for real core format** — the `_parse_results()` regex expected a `--- [score] source ---` format that no real `memtomem-server` ever produced; core's actual compact output (`[rank] score | source > hierarchy`) was collapsed into a single garbage result with wrong score. Rewritten to match core's `_format_compact_result` output. The fake test server now emits the real format so integration tests validate the production parsing path.
- **Forward `context_window` to MCP call** — `context_window` configured in `SurfacingConfig` was silently swallowed by `**kwargs` and never sent to the core server. Now forwarded as an explicit parameter.

### Fixes

- Normalize `list[str]` namespace to comma-separated string before MCP call (core's `mem_search` accepts `str | None`; `NamespaceFilter.parse()` handles comma-separated values)
- Widen source-file regex from `.md`-only to any file extension
- Widen namespace badge regex to support hyphens, dots, and other non-word characters
- Fix mypy errors in `observability/tracing.py` — `Langfuse(**kwargs)` kwargs typed as `dict[str, Any]` instead of `dict[str, str]`

### Testing

- 975 automated tests (up from 963)
- New `test_core_format_contract.py` — 12 contract tests with snapshots of core's real formatter output (namespace badge, context window position, non-.md sources)
- Verified end-to-end against real `memtomem-server` v0.1.7

## [0.1.4] — 2026-04-12

### New Features

- **Compression ratio guard** (#20) — post-compression check detects when a strategy cuts below the dynamic retention floor; records `compression_strategy` and `ratio_violation` in `proxy_metrics.db`
- **Compression feedback tool** (#21) — `stm_compression_feedback` lets agents report information loss from compressed responses; `stm_compression_stats` shows aggregated feedback counts by kind and tool
- **Ratio guard fallback** (#22) — boundary-aware truncate fallback when compression overshoots the retention floor
- **3-tier fallback ladder** — progressive → hybrid → truncate; new hybrid tier preserves document structure (head + TOC) for content with ≥ 3 headings that is too small for progressive chunking
- **Per-tool `retention_floor`** — override the global dynamic retention scaling per server or per tool via `stm_proxy.json`
- **Compression auto-tuner** — `stm_tuning_recommendations` MCP tool analyses proxy metrics and produces per-tool recommendations (budget increase/decrease, strategy pinning, feedback-driven strategy changes)
- **Nested Langfuse sub-spans** — `proxy_call_clean`, `proxy_call_compress`, `proxy_call_surface`, `proxy_call_index`, `proxy_call_cache_hit` nested under the top-level `proxy_call` observation via OpenTelemetry context propagation
- **Langfuse sampling** — `MEMTOMEM_STM_LANGFUSE__SAMPLING_RATE` (0.0–1.0) to control tracing volume; metrics recording is never affected by sampling

### Improvements

- LLM fallback signal in `compression_strategy` metric (e.g. `llm_summary→privacy_fallback`)
- Embedding scorer fallback count exposed in `CallMetrics.scorer_fallback` + DB column
- SKELETON `body_trimmed_chars` metadata in compression footer
- Convention suffix in proxied tool descriptions for progressive/selective delivery
- Startup warning when `compression != none` but `auto_index` is disabled

### Docs

- 3-tier fallback ladder diagram in compression.md
- `retention_floor` config reference in configuration.md
- 7 → 10 MCP tools in cli.md (`stm_compression_feedback`, `stm_compression_stats`, `stm_tuning_recommendations`)
- Langfuse nested span table and sampling config in operations.md

### Testing

- 963 automated tests (up from 800)

## [0.1.3] — 2026-04-11

### Fixes

- **Drop phantom `memtomem` runtime dependency** — `pyproject.toml` declared `memtomem>=0.1,<0.2` as a runtime dep, but nothing in `src/` or `tests/` imports `memtomem`: the package talks to the LTM core exclusively through the MCP protocol, as documented in `README.md` and `CONTRIBUTING.md` and required by the invariant in `CLAUDE.md`. The stray entry silently pulled `memtomem` into every `pip install memtomem-stm`, putting the dependency graph at odds with all three documents. Runtime behavior is unchanged; only the dependency graph is cleaner now.

## [0.1.2] — 2026-04-10

### Critical

- **Fix server lifespan not connected** — `app_lifespan` was assigned to a non-existent `_lifespan_handler` attribute on FastMCP, making the entire server non-functional when run via CLI. Now passed via the `lifespan=` constructor kwarg.
- **Propagate upstream `isError` flag** — upstream tool errors were silently converted to success responses. Now raises `ToolError` so `isError=true` is preserved in the proxied response.

### Fixes

- Fix `_surfaced_ids` set pruning modifying a set during iteration (potential `RuntimeError` on CPython 3.12+); now uses snapshot via `itertools.islice`
- Fix `_parse_results` regex splitting on `---` inside content (YAML frontmatter, markdown horizontal rules); now requires score bracket `[N.N]` after separator
- Fix `_parse_scratch_list` truncating keys containing `: ` (e.g., `db: config`); now uses `rfind` heuristic anchored on trailing `...` marker
- Record metrics for non-text-only responses (images, embedded resources) instead of returning silently
- Pass original arguments (with `_context_query`) to surfacing on cache hit so the agent's query hint is preserved
- Snapshot config once per request in `_call_tool_inner` to prevent intra-request inconsistency from hot-reload
- Guard against double `start()` leaking connections by closing previous stack first
- Normalize `\r\n` and `\r` to `\n` in content cleaning before processing
- NFKC-normalize text before injection pattern matching to defeat Unicode confusable bypasses (Cyrillic, fullwidth)
- Add CJK sentence-end punctuation (`。！？`) to `_find_break` for better truncation points in East Asian text
- Widen UUID-based IDs from 12 hex (48 bits) to 16 hex (64 bits) to reduce collision probability
- Add `ProxyCache.stats()` thread-safety lock
- Wrap `_fastmcp_compat` private API access (`_tool_manager._tools`) in try/except for resilience against MCP SDK updates
- Move `feedback_tracker` creation inside `mcp_adapter` success guard so feedback endpoints are not activated when surfacing init fails

### Docs

- Add `stm_proxy_health` tool to cli.md tool table (was missing; tool count 6 → 7)
- Correct README tool count (6 → 7)
- Remove `selective` from auto-selection flowchart in compression.md (`auto_select_strategy` never returns SELECTIVE)
- Update Note to list `selective` alongside `progressive` and `llm_summary` as opt-in only

### Testing

- 800 automated tests (33 new in `test_qa_round3.py`)

## [0.1.1] — 2026-04-10

### CLI
- `mms -h` short flag now works (previously only `--help`)
- `mms status` and `mms list` now show compression strategy and max_chars per server
- Add `auto` to `--compression` choices and set it as the default (aligned with `ProxyConfig.default_compression`)
- Validate `--prefix` format (must start with a letter, no `__`) and warn on duplicate prefixes
- Require `--command` for stdio transport, `--url` for sse/streamable_http transport
- Support quoted paths with spaces in `--args` (via `shlex.split`)

### Fixes
- Resolve all mypy type errors across proxy and surfacing modules (assert guards for optional AsyncClient)
- Fix `cache.clear(tool=X)` without `server` silently wiping entire cache instead of filtering by tool
- Fix `proxy.enabled` field being ignored at runtime — server now skips upstream connections when disabled
- Fix non-deterministic ordering in feedback rating error message

### Docs
- Add uv install options to README and Langfuse extra install sections
- Add CHANGELOG, CONTRIBUTING, and SECURITY files
- Sync LICENSE copyright and pyproject authors with parent memtomem repo
- Align `stm_proxy_stats` example output in operations.md with actual code
- Document `[proxied]` tool description prefix and `{prefix}__{name}` naming convention
- Document that progressive delivery skips memory surfacing
- Clarify hot-reload scope (per-server settings only; adding/removing servers requires restart)
- Fix stale `min_result_retention` docstring (0.5 → 0.65)

### Meta
- Correct pyproject Homepage/Repository URLs

## [0.1.0] — 2026-04-10

Initial open-source release.

### Proxy pipeline
- 4-stage pipeline: CLEAN → COMPRESS → SURFACE → INDEX
- MCP server entrypoint (`memtomem-stm`) and proxy CLI (`memtomem-stm-proxy` / `mms`)
- Transparent proxying for upstream MCP servers over stdio, SSE, and HTTP
- Per-upstream namespacing via `--prefix` (e.g. `fs__read_file`)

### Compression
- 10 strategies with auto-selection by content type
- Query-aware budget allocation (more tokens for query-relevant content)
- Zero-loss progressive delivery (full content on request via cache)
- Model-aware defaults

### Memory surfacing
- Proactive surfacing from a memtomem LTM server via MCP
- Relevance threshold gating (configurable)
- Rate limit + query cooldown
- Session and cross-session dedup
- Write-tool skip (no surfacing on mutations)
- Circuit breaker with retry + exponential backoff

### Caching
- Response cache with TTL and eviction
- Surfacing re-applied on cache hit (injected memories stay fresh)
- Auto-indexing of responses into LTM (when configured)

### Safety
- Sensitive content auto-detection (skip caching/indexing of responses with detected secrets)
- Circuit breaker per upstream
- Configurable write-tool skip list

### Observability
- Langfuse tracing (optional extra: `pip install "memtomem-stm[langfuse]"`)
- RPS, latency percentiles (p50/p95/p99), error classification, per-tool metrics
- `stm_proxy_stats` MCP tool for in-agent inspection

### Horizontal scaling
- `PendingStore` protocol with InMemory (default) and SQLite shared backends

### Testing
- 767 automated tests
- CI: GitHub Actions (lint, typecheck, test)

### Related projects
- [**memtomem**](https://github.com/memtomem/memtomem) — Long-term memory infrastructure. memtomem-stm surfaces memories from a running memtomem MCP server; the two communicate entirely through the MCP protocol with no shared Python dependency.
