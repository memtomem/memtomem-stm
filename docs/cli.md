# CLI Reference

memtomem-stm ships three interchangeable console scripts. All three resolve to
the same Click group; a TTY invocation prints management help and a piped-stdin
invocation starts the MCP server:

| Script | Purpose |
|--------|---------|
| `memtomem-stm` | Full product-name entrypoint |
| `memtomem-stm-proxy` | Compatibility entrypoint |
| `mms` | Short entrypoint recommended for client registration |

```mermaid
flowchart LR
    User["you"] -->|edit config| MMS["mms<br/>(= memtomem-stm-proxy)"]
    MMS -->|writes| Conf["~/.memtomem/<br/>stm_proxy.json"]
    Conf -.->|hot reload| Server
    Client["AI client<br/>(Claude Code, …)"] -->|MCP| Server["memtomem-stm<br/>(MCP server)"]
    Server --> Up["upstream<br/>MCP servers"]
```

The `mms` short form pairs with memtomem core's `mm` CLI: `mm` for long-term memory, `mms` for the STM proxy. Use whichever name you prefer; the docs below use `mms` for brevity.

Bare invocation dispatches on stdin: from a terminal it prints CLI help, while
piped stdin starts the MCP server. This lets `memtomem-stm`,
`memtomem-stm-proxy`, and `mms` all work as MCP server commands.

## Choose a reference

- [Gateway commands](reference/cli-gateway.md): setup, registration,
  diagnostics, statistics, and tuning
- [Hook and daemon commands](reference/cli-hooks.md): native PostToolUse bridge
- [Project and host commands](reference/cli-projects.md): registry and
  project-scoped MCP management
- [STM MCP tools](reference/mcp-tools.md): default and opt-in tool schemas

This page retains the detailed command sections and legacy anchors used by
existing links. The split references above are the faster entrypoints for new
readers.

## `mms` (= `memtomem-stm-proxy`)

```
Usage: mms [OPTIONS] [COMMAND] [ARGS]...

  memtomem-stm proxy gateway management.

Options:
  --version   Show the version and exit.
  -h, --help  Show this message and exit.

Commands:
  add        Add an upstream MCP server to the proxy configuration.
  config     Inspect and validate the proxy config file.
  daemon     Manage the shared local surfacing daemon.
  doctor     Diagnose the proxy setup end-to-end (passive unless measuring LTM).
  eject      Restore imported upstream(s) to their host MCP client, then...
  gateway    Inspect and configure Toolgraph-backed gateway policy.
  health     Check upstream server connectivity.
  hook       Bridge a host's built-in tool calls into STM (PostToolUse...
  host       Host-config inspection and sync.
  import     Import MCP definitions from host configs into the mms registry.
  init       Guided first-time setup for memtomem-stm.
  list       List configured upstream servers.
  project    Project-scoped MCP management.
  prune      Remove direct registrations for STM upstreams that are...
  register   Register memtomem-stm with an MCP client.
  remove     Remove an upstream MCP server from the proxy configuration.
  selection  Replay, evaluate, and label tool-selection telemetry.
  stats      Show proxy compression and surfacing stats from the...
  status     Show proxy gateway config summary (path, enabled flag,...
  surfacing  Toggle proactive memory surfacing for an upstream server.
  try        Compare original and compressed responses on a local issue thread,...
  tune       Preview and apply per-tool compression tuning recommendations.
  version    Show the installed memtomem-stm version.
```

Commands that operate on the proxy configuration accept `--config TEXT`. An
untyped flag resolves `MEMTOMEM_STM_PROXY__CONFIG_PATH` — the same variable
the proxy server reads — before falling back to `~/.memtomem/stm_proxy.json`,
so precedence is: explicit `--config` > env `CONFIG_PATH` > default. Registry,
project, host, hook, and version commands have their own option surfaces; use
each command's `--help` output as the source of truth.

`mms --version` and `mms version` both print `memtomem-stm X.Y.Z` — the flag is the idiomatic Click form, the subcommand is kept for backwards compatibility.

Output is colorized when writing to a terminal; set `NO_COLOR=1` to disable. JSON output (`--json`) and non-TTY streams (pipes, CI) are never colored.

The `--json` single-document contract covers well-formed invocations: success and operational failures (including a config write-lock timeout) emit exactly one JSON object on stdout. That includes a config file the command cannot read or parse: `add`, `remove`, `prune`, `eject`, `status`, `list`, `health`, `gateway status`, `gateway explain`, `tune` and `project route` then emit `{"action": ..., "ok": false, "error": "config_unreadable" | "config_invalid", "message": ..., "path": ...}` with exit 1 — `config_unreadable` when the file cannot be read (which includes a path whose `..` the OS cannot step through, such as `nope/../proxy.json` with `nope` absent: these commands no longer use the file beside it, while `mms config validate` reports a `..` after a missing component as a missing file, as the server reads it), `config_invalid` when it is not UTF-8, not JSON, not a JSON object, or has an `upstream_servers` that is not an object (`null` included) — while the same human error still goes to stderr. The remaining operational failures of `tune`, `gateway status`, `gateway explain` and `project route` carry their own codes in the same envelope (#1138): `tune` emits `config_not_found` (no file), from its typed validation with the environment overlay `config_invalid` or `config_unreadable`, and `store_invalid` (with `stores`) when SQLite cannot open or read its metrics or feedback database file; `gateway status` and `gateway explain` read the config the way the server starts and emit `config_invalid` when the file fails typed validation with the environment overlay or the `MEMTOMEM_STM_*` settings would stop the server from starting, `config_unreadable` when the file cannot be read at that point (a `MEMTOMEM_STM_*` value that decodes to more than 100 levels, or nests too deeply to parse, is `config_invalid` once that read reaches it; any other recursion in that read is `config_invalid` through a backstop), and `gateway explain` adds `source_not_bundle`, `profile_mismatch`, `bundle_unreadable` and `bundle_invalid` (the last two with `bundle_path`) and `unknown_tool` (with `tool_key`); `project route` emits `project_not_initialized`, `project_not_found`, `project_ambiguous`, `project_missing` and, with `--apply`, `result_invalid` when the routed file would fail validation (nothing is written). **Usage errors are outside it** — a malformed invocation (unknown flag, missing argument, an incompatible flag combination such as `add --json --from-clients` without `--all`/`--select`, or `tune --json --apply`) gets Click's standard plain-text usage message on stderr with exit 2 and an empty stdout, same as every read-only `--json` command today. One precedence note: the config write lock wraps the whole command (as it does for every mutator), so under contention a malformed invocation can surface the exit-1 lock-timeout error before argument validation ever runs. For the four mutating result-summary commands (`add` / `remove` / `prune` / `eject`) that timeout is itself rendered in `--json` mode as the JSON envelope (`"error": "config_lock_timeout"`), and so are the other two failures of the write path: `config_lock_unavailable` when the lock file cannot be created or opened, and `config_write_failed` (with `path`) when the pre-apply backup or the atomic replace fails — in both cases the failing write leaves the file as it was (a command that saves twice may already have landed its first save), and the `message` names the step and the exception type, or, for a [number STM cannot write](#numbers-stm-cannot-write), the field that holds it; a `tune --json` preview is outside all three, because it neither takes the config write lock nor writes the proxy config, and `tune --json --apply` tries to take the lock before it checks the flag combination, so a lock timeout or a lock file that cannot be opened reaches it as Click's plain `Error:` line on stderr, with exit 1 and an empty stdout, not as the envelope. The same envelope carries `config_env_rejected` when the bare `MEMTOMEM_STM_PROXY` variable is rejected — not valid JSON, a JSON value other than an object or `null`, or nested too deeply — which the server also refuses to start on: every command that writes `stm_proxy.json` (`add`, `init`, `remove`, `surfacing <name> on|off`, `prune`, `eject`, `tune --apply`, `gateway mode --apply`, `project route --apply`) then writes nothing and exits 1, with or without `--config`, because a rejected block is dropped whole along with any `config_path` it named (#1596). The `message` names the variable, never its value. Two invocations that never write `stm_proxy.json` are not refused when `--config` names the file: `init --resume` on an existing file (it only registers clients, and registration runs its own environment checks) and `eject --keep` (it only restores the host entry). Like the lock timeout the refusal comes before the command's own checks, so an invocation that would fail one of those reports it instead: `add --json --from-clients` without `--all` or `--select` gets the `config_env_rejected` document, and `tune --json --apply`, whose `--json` is a preview format, gets the plain `Error:` line with exit 1 and an empty stdout instead of its usage error. Click's parser errors, such as an unknown option, still come first. Invocations that do not write (`prune --dry-run`, `eject --dry-run`, previews, `surfacing <name>`) are not refused, except `tune`'s preview, which opens the metrics and feedback stores and is refused the same way (`config_env_rejected` in its `--json` document).

On a stdout whose encoding is not UTF-8, a `--json` document is written with ASCII characters only: each non-ASCII character is a `\uXXXX` escape, and the document parses to the same value it has on a UTF-8 stdout. A redirected stdout on Windows is often cp1252, where a server named `문서` could not be written at all. The rule looks at the encoding's name, so text the encoding could carry (Korean on cp949) is escaped too. `PYTHONUTF8=1` makes stdout UTF-8 unless `PYTHONIOENCODING` names another encoding.

Text output on such a stdout writes only the characters its encoding lacks as `\uXXXX` (on one that claims ASCII, reports are written in UTF-8), so Korean stays readable on cp949. That includes STM's own sentences: cp949 has no em dash, which comes out as `\u2014`. The JSON preview of `mms gateway mode` follows the `--json` rule above. A few encodings change a character without rejecting it (shift_jis writes `¥` as a backslash), and in a sentence that is not corrected. A command printed to be copied is not escaped, because it would then name another server or file; when it would not survive the encoding, `# copy/paste hint unavailable: …` is printed in its place. On stderr, commands follow the same rule, checked against the encoding of stderr, and the JSON fragment that `mms eject` prints for a restore by hand is written in ASCII when stderr lacks a character of it. The rest of the text there is escaped by Python itself, which can write `\xe9` or `\U0001f600` instead of `\uXXXX`.

### `init`

```
Usage: mms init [OPTIONS]

Options:
  --config TEXT             [default: (~/.memtomem/stm_proxy.json)]
  --no-validate             Skip the connectivity probe entirely (default:
                            prompt, probe on yes).
  --mcp [claude|json|skip]  Legacy alias for --client, kept for older
                            scripts: 'claude' = `claude mcp add`, 'json' =
                            write .mcp.json, 'skip' = no registration. Omit
                            both flags for the interactive prompt.
  --client [auto|claude|codex|json|skip]
                            Select a downstream client (the current flag;
                            --mcp is the older alias).
  --resume                  Continue registration when config already exists.
  --demo                    Use the bundled deterministic read-only demo.
  --freshness [live|balanced|reuse]
                            Cache freshness preset. [default: balanced]
  --allow-project-configs  Acknowledge project-local discovery.
  --replace-registration   Replace an existing selected-client registration.
  --save-unverified        Explicitly acknowledge saving after a failed probe.
  --json                   Emit one secret-safe JSON result document.
  --prune-originals         After a successful import + registration, remove
                            the direct registrations from the source MCP
                            clients mms can write, so tools route through STM
                            only; a Cursor registration is reported with the
                            manual edit instead. TTY callers get
                            a single y/N prompt (default No); non-TTY
                            scripted callers must pass the flag explicitly.
                            When registration is skipped, nothing is removed
                            and this prompt is not shown.
  --lang [en|ko]            Primary content language preset for token-aware
                            budgets. 'en' writes no language-specific fields.
                            'ko' sets the calibrated Korean budget preset.
```

Interactive wizard for the first-time setup. It first looks for servers in existing MCP client configs and imports the ones you pick — several are allowed; project-local entries are offered only with `--allow-project-configs`, and entries for STM or its LTM server, recognized as described under [`prune`](#prune), are not offered. Picking none exits without writing a config. If no entry is eligible (this can happen even when client config files exist), it prompts for one upstream server (name, prefix, transport, command/URL). `--demo` skips discovery and configures the bundled read-only demo server; its entry carries a tool override that gives `demo_issue_thread` the settings `mms try` reads that thread under (selective compression, a configured budget of 2,000 characters), and a fresh demo setup ends by printing a request to give the client (not under `--json`). Either way it optionally probes connectivity, writes the config, then offers a 3-way MCP-client registration prompt. In an interactive setup where `./.mcp.json` is already the proxy config (the same path, or one existing file), the prompt comes after the probe but before the config is written, and choosing **Generate `.mcp.json`** while that still holds is refused before `init` writes either file; the answers are still read in the same order:

1. **Add to Claude Code** — shells out to `claude mcp add` for you.
2. **Generate `.mcp.json`** — writes a project-scoped snippet in the current directory, then prints per-client paste targets for Cursor, Windsurf, Claude Desktop (OS-appropriate path), and Gemini CLI.
3. **Skip** — prints a manual-registration cheat sheet (`claude mcp add` one-liner plus a generic `mcpServers` JSON stanza) so you can wire it up by hand later.

Use `--client auto|claude|codex|json|skip` to pre-answer the prompt from scripts, CI, or any caller where stdin isn't a TTY — interactive callers should omit the flag. `--mcp claude|json|skip` is the older flag, kept for older scripts; passing both flags fails.

Without `--resume`, aborts if the config file already exists. `--resume`
preserves the config and re-enters client registration; use [`register`](#register)
to run registration directly, [`add`](#add) to add servers, or [`list`](#list)
to inspect the current state. No path overwrites a configuration that exists
when `init` checks for one; the window that remains is described below.

A fresh `init` checks `--config` once when it starts and again right before it
writes the config, after the prompts and the validation probe that come before
the save. If the path now resolves to a different file (a symlink retargeted,
removed, or changed only in letter case) or a file has appeared there, `init`
saves nothing, registers nothing and exits 1, and leaves that file as it is
(under `--json`: `setup_failed`, or `config_unreadable` when the path can no
longer be examined). This is a second check, not a guarantee: the path can
still change between it and the write. When `--prune-originals` runs after
registration, the write that records the prune in the proxy config goes to the
path `init` resolved for the save, so a `--config` symlink retargeted after the
save no longer redirects it; a change to the saved file itself, such as
replacing it with a symlink, is not detected.

`--freshness` picks the response cache's global TTL (`cache.default_ttl_seconds`) for the new config:

| Preset | TTL written | Meaning |
|--------|-------------|---------|
| `live` | `0` | never serve a cached response — every call hits the upstream |
| `balanced` (default) | *(none written)* | schema default of 3600 s (1 h) applies |
| `reuse` | `86400` | serve cached responses for up to a day — cheapest, staleness-tolerant |

It only seeds the initial value; edit `cache.default_ttl_seconds` (or per-tool/per-server `cache_ttl_seconds`) later — see [caching](caching.md).

Validation is **advisory**: probe failures are reported as warnings, and a failed probe alone does not stop the config from being written. That way a flaky network or a cold upstream doesn't block setup; re-run `mms health` later once things are up.

When you import servers that were already directly registered in a source MCP client (`~/.claude.json`, `.mcp.json`, Claude Desktop, Cursor), `init` leaves the direct registrations in place by default — source-client configs are read-only unless you opt in. Pass `--prune-originals` to collapse the dual-path in the same session for the sources `mms` can write; on a TTY you instead get a single y/N prompt (default No). Neither happens when `init` keeps a registration that it cannot tell is STM reading this config; see [`register`](#register). A Cursor registration is never collapsed: `mms` writes no Cursor config, so it is reported with the edit to make and the dual path stays until you make it. If an imported server was itself named `memtomem-stm` and the registration replaced it, that entry is now STM's, so it is neither removed nor named in the hints; with or without the flag, the original goes to `~/.memtomem/pruned_upstreams.json` and is recorded as pruned. If that file cannot be written, `init` says so and does not record it. When you skip the registration (`--client skip`, `--mcp skip`, choice 3, or `--json` without a client), `init` leaves every original in place, `--prune-originals` or not, and does not ask: this run gave no client a way to reach those servers through STM. It prints `mms prune --all --config <path> --dry-run` instead, whose output also lists the Cursor entries with the edit to make. Register STM with this config first, then run that command from the same directory, since project and local entries are looked up from there. Skipped the prompt or didn't pass the flag? Run [`prune`](#prune) afterwards to clean up without re-running the wizard.

#### Claude Code plugin servers

An enabled Claude Code plugin can register its own MCP server (shown in `/mcp` as `plugin:<plugin>:<server>`). Those servers live in the plugin, not in any file above, so `init`, [`add --from-clients`](#add) and [`prune`](#prune) list them in a note instead of offering them for import: the server name, its transport and the plugin's scope, and nothing from its command line, environment, headers or URL, which can carry credentials. To route one through STM, register it with `mms add ... --validate`, and once it validates, disable the plugin's copy (`/mcp`, or `claude plugin disable <id>` to turn the whole plugin off). The list comes from `claude plugin list --json`, run in the current directory when `claude` is on `PATH` (about 0.6 s); if that call fails, the commands print a one-line note and carry on without the list. A server you disabled in `/mcp` is left out when Claude Code's config ([which file](#which-claude-code-config-stm-reads)) lists it under `disabledMcpServers` in the project entry Claude Code uses for the directory you run the command from — that is where `/mcp` records it, and `claude plugin list --json` does not reflect it. That entry is keyed by the root of the repository the directory is in (the nearest `.git` directory), or by the directory itself outside any repository (measured on Claude Code 2.1.316, macOS; the `/`-separated form STM uses on Windows follows Claude Code's code and was not measured there). In a linked worktree, a submodule or behind a symlinked `.git`, no disables are read, so the server is listed: Claude Code files a worktree under its main checkout only after path checks STM does not reproduce. When STM cannot tell which file Claude Code reads its config from, no disables are read either. In either case the note says so under its list ("Servers you disabled in `/mcp` may still be listed", with the reason), and `doctor` appends the reason to its warning. The note goes wherever the command prints it, on stderr under `--json`, and `init --json` prints no note; every `--json` document that carries `plugin_bypass` also carries the reason beside it as `plugin_bypass_disables_unread`: `"no_key"` when STM cannot tell which project entry Claude Code uses for the directory, `"no_config"` when STM cannot tell which file Claude Code reads its config from, and `null` otherwise — including when no row is listed, and when `plugin_bypass` itself is `null`. `null` means STM recorded no reason, not that the disables were checked: disable data that cannot be read never hides a server, and gives no reason either. A plugin's install record at local or project scope is also skipped when it was made in another repository, so a plugin is left out when that leaves none of its installs: Claude Code lists it as enabled but runs its servers only in a repository it was installed in (a clone whose `.claude/settings.json` enables a plugin, or `claude plugin enable --scope local` without an install, runs none). The repository is read from `.git` directories only, and an install is skipped only when both repositories are known and neither contains the other, so when the current directory or the install is in a linked worktree, a submodule or behind a symlinked `.git`, on Windows, or with `GIT_DIR`, `GIT_WORK_TREE` or `GIT_COMMON_DIR` set, the server is listed as before. Under `--json`, the rows are in a `plugin_bypass` array of `{"plugin_id", "server", "runtime_name", "transport", "scope"}` objects, and `init --json` carries it on success and failure alike — `null` when init never asked (`--demo`, `--resume`, or a failure before discovery), since `[]` would claim there are none. The config write-lock failures (`config_lock_timeout`, `config_lock_unavailable`) and `config_env_rejected` are the envelope every mutator shares and carry neither `plugin_bypass` nor `plugin_bypass_disables_unread`: init has not started when they are raised.

```bash
mms init                          # interactive wizard
mms init --no-validate            # skip the connectivity probe prompt entirely
mms init --client claude          # scripted: auto-register with Claude Code
mms init --client skip            # scripted: write config, print paste hints, exit
mms init --client claude --prune-originals  # scripted: import, register, remove writable direct registrations
mms init --lang ko                # Korean-content preset for token-aware budgets
mms init --demo --client auto     # shortest native Windows/macOS/Linux path
mms init --resume --client codex  # continue an existing setup
```

#### Which Claude Code config STM reads

Claude Code keeps its user-scope servers, its per-project (`local`) servers and its `/mcp` disables in one global config file, and STM reads that file the way Claude Code 2.1.316 picks it (read from its executable and measured on macOS; Linux and Windows follow the same code, with the home directory taken from `HOME`, or `USERPROFILE` on Windows, and were not measured): `$CLAUDE_CONFIG_DIR/.claude.json` when `CLAUDE_CONFIG_DIR` is set to an absolute path, `~/.claude.json` otherwise. Within it, the project entry is the one Claude Code uses for the current directory: the root of the repository the directory is in (the nearest `.git` directory), so a subdirectory finds the servers registered at the repository root, or the directory itself, with symlinks resolved, outside any repository. `claude mcp add` and `claude mcp remove`, which `prune` and `eject` run, inherit the same environment, so they act on the entry STM read. Both check again right before each of those calls and refuse when STM can no longer tell which file is in use (a legacy `.config.json` appearing mid-run: a `prune` row becomes manual if this happens before planning and failed after, and `eject --force` says when its pre-remove already ran); a config edited or replaced while they run is not detected.

STM reads nothing from Claude Code's global config, and says so, when it cannot tell which file Claude Code uses: `CLAUDE_CODE_CUSTOM_OAUTH_URL` is set (Claude Code then reads a differently named file); `CLAUDE_CONFIG_DIR` is set but empty (Claude Code then uses a `.config.json` in its own working directory when there is one), relative, or has a `.` or `..` component (Claude Code joins paths lexically, while macOS and Linux resolve `..` through symlinks); the home directory is unset, relative or has such a component; or a legacy `.config.json` exists in Claude Code's config directory (`$CLAUDE_CONFIG_DIR`, or `~/.claude`), which Claude Code may use instead. The same holds when the file exists but is not a readable JSON object, a FIFO or other non-regular file included. `init`, `add --from-clients` and `prune` then print `Note: Claude Code user and project servers were not read: <reason>.` and work with the other sources; when STM cannot tell which file is in use, [`eject`](#eject) to a Claude Code target refuses before touching any host config, and so does Claude Code registration (`init` and `register` with `--client claude`, or `auto` resolving to it), before it runs `claude mcp get`, `remove` or `add`, since STM cannot rule out that the file `claude mcp add` writes is the proxy config — use `--client json`, or register by hand once you have confirmed which file Claude Code uses; `mms host status` and `sync` report the entries those sources hold as `not_inspected` and keep them (see [`mms host`](#mms-host--host-config-drift-inspection-and-sync)). In a linked worktree, a submodule or behind a symlinked `.git`, the project entry is not read either — the same commands print `Note: Claude Code project servers were not read: <reason>.` when the config has project entries — because Claude Code files a worktree under its main checkout only after path checks STM does not reproduce. The one exception is the check `init` makes before it prunes beside a `memtomem-stm` entry it kept: it looks at that name in every project, and such an entry can stop the prune but never allow it (see [`register`](#register)). [`mms import`](#mms-import--populate-the-registry-from-host-configs) names each skipped source on its own stderr line instead — `Note: Claude Code (user) not inspected: <reason>.`, and the same for `Claude Code (project)` and `.mcp.json (project)`. When STM cannot name the project entry (the worktree, submodule and symlink cases above), `mms import` reports `Claude Code (project)` as skipped whenever the config is a non-empty object, with or without project entries; an empty `{}` gives no note.

Before it writes its proxy config, STM refuses a destination it identifies as one of Claude Code's config files. A `--config` that is — or, once created, would be — `.claude.json` or `.claude-custom-oauth.json` in `CLAUDE_CONFIG_DIR` (or the home directory when it is unset or empty), or the legacy `.config.json` in `CLAUDE_CONFIG_DIR` (or `~/.claude` when it is unset), is refused by every command that writes the proxy config, before that write and before any validation probe, host change, prune backup-log entry or `tune --apply` / `project route --apply` backup slot. The `--json` error code is `config_path_is_claude_config`. The comparison follows symlinks and hard links, and when STM cannot tell — an absent file under an absent directory with the same name as an absent Claude Code file, a case variant of an absent file, or a path it cannot probe — it refuses. Read-only commands, previews (`--dry-run`, `tune` without `--apply`) and `eject --keep` are not affected. Files STM cannot name the way Claude Code does are not covered: a relative `CLAUDE_CONFIG_DIR` or one with a `.` or `..` component, the legacy file in Claude Code's working directory under an empty one, and another environment's `CLAUDE_CONFIG_DIR`; nor is a symlink retargeted between the check and the write. If your proxy config already sits at such a path, move it to another path and pass that.

### `register`

```
Usage: mms register [OPTIONS]

Options:
  --config TEXT             Path to the proxy config (must already exist —
                            run `mms init` first).  [default:
                            (~/.memtomem/stm_proxy.json)]
  --mcp [claude|json|skip]  Legacy alias for --client, kept for older
                            scripts: 'claude' = `claude mcp add`, 'json' =
                            write .mcp.json, 'skip' = print manual hints.
                            Omit both flags for the interactive prompt.
  --client [auto|claude|codex|json|skip]
                            Select the downstream client (the current flag;
                            --mcp is the older alias).
  --replace-registration   Replace an existing selected-client registration.
  --json                   Emit one secret-safe JSON result document.
```

Re-runs the 3-way MCP-client registration prompt from `init` without re-entering the first-time setup wizard. Use this after `mms init` if you initially picked "skip", or when registering the same STM install with a second client.

Requires that `mms init` has already been run so the config file exists — otherwise exits with an error and a hint. Safe to re-run: pre-checks the selected client's existing registration and defaults to **keep** when already registered (no-op — existing registration is preserved even with `--client claude`).

The pre-check looks for a server named `memtomem-stm` and, when there is none, for `mms`, the shorter name the [`health --names`](#health) note suggests. An `mms` entry is kept and nothing is added beside it. That is a name match, so `--replace-registration` refuses instead of touching it, and says how to remove it (a `<client> mcp remove` command, or editing `.mcp.json`). When both names exist, only the `memtomem-stm` entry is kept or replaced. If replacing it in Claude Code fails at the add and the command falls back to `.mcp.json`, it writes `memtomem-stm` there even beside an `mms` entry, so that the run does not end without a registration. If the `mms` entry is not STM, `--client skip` prints the manual steps.

Replacing a `.mcp.json` entry keeps the fields STM does not set, such as `timeout`, with one exception: what an entry holds for reaching a remote server. `url`, `headers`, `headersHelper` and `oauth` are removed, and `type` unless it is `"stdio"`, so that the entry does not go on naming the old server beside STM's command. `env` is merged with STM's only when the replaced entry was a stdio one (no `type`, or `"stdio"`, and a non-empty `command`); otherwise it is dropped, because it configured no process. No copy of what is removed is kept, unless `init` imported that entry.

Replacing a Claude Code registration removes the user-scope entry and adds a new one:

- Before the remove, the command checks that the current directory's `.mcp.json`, where a failed add falls back to, can take the entry. If it cannot (for example, it is not valid JSON), nothing is removed and the command exits 1.
- If `claude mcp remove` does not report success, nothing is added and the command exits 1. This is what happens to a registration in local or project scope: `claude mcp get memtomem-stm` finds it, but only user scope is replaced.
- If the add fails and the entry goes to `.mcp.json`, the output says that the user-scope registration was removed. Choosing Replace at the prompt does not cover a `memtomem-stm` entry the file already has: that one is kept as it is, and the output says that it was not checked. If the fallback fails too, the command exits 1 and says that STM is registered nowhere by this run.

A client's JSON config that holds a number STM cannot write back is not rewritten: a number beyond the range of a float, such as `1e400`, or a `NaN` or `Infinity` literal, which is not JSON although Python reads it. Written back, each would become a literal that a strict parser refuses for the whole file. `register` exits 1 and leaves `.mcp.json` as it is, and so does `init` at its registration step, with the proxy config already saved; a replacement in Claude Code checks this before the remove, where its fallback would write the file. An entry that is kept is not affected, because nothing is written. The same rule holds wherever `mms` rewrites such a file: [`prune`](#prune) for the Claude Desktop config, and [`eject`](#eject) for that config and `.mcp.json`, exit 1 with the file untouched, `init --prune-originals` and `add --import --prune` report the entry as not removed and exit 0, and `mms hook install` and `mms hook uninstall` refuse for Claude Code's and Cursor's hook files, in a preview too. `prune --dry-run` and `eject --dry-run` do not check. An entry in `.mcp.json` or in Claude Code's own config is pruned by `claude mcp remove`, which this rule does not cover. The rule looks at the text to be written, so a change that itself takes the only such number out of the file is not refused by it. Pruning an entry that holds one is refused for another reason, and STM's own files have their own rule: see [below](#numbers-stm-cannot-write).

If `claude mcp add` times out, is killed or cannot be run (a missing CLI aside), on a first registration too, the entry may or may not have been added. The command does not fall back to `.mcp.json`, because that could leave two registrations; it exits 1 and names the lookup to run by hand. `init` does the same after it has saved the config, and prunes nothing.

For Claude Code and Codex the pre-check runs `<client> mcp get` and waits up to 15 seconds for each name, because `claude mcp get` starts a registered server before it answers. If a lookup times out, fails to run or ends with a status other than 0 or 1, the command adds nothing, exits 1, and names the lookup to run by hand. A client CLI that is not installed is not such a case: Claude Code falls back to `.mcp.json`, and Codex reports the missing CLI. `init` does the same at its registration step, after the config is saved. When `init` keeps an `mms` entry, it also leaves the imported servers' original client entries in place, even with `--prune-originals`: the `mms` server may not be STM, and it may be one of those originals. Run [`prune`](#prune) once STM is registered. The same holds when `init` keeps a `memtomem-stm` entry in Claude Code or `.mcp.json` that it does not recognize as STM: the pre-check matched the name only. In Claude Code every scope that has the name must hold STM, and a scope that is there but cannot be read stops the prune too: an invalid `.mcp.json`, for example, or an `mcpServers` that is not an object. A `NaN` or `Infinity` literal makes a file invalid here, because Claude Code uses no server from such a `.mcp.json`; a large number such as `1e400` does not. In a linked worktree or a submodule STM cannot tell which project entry in Claude Code's config is used, so an entry of that name in any project must pass; an entry that is right for another checkout can therefore stop the prune. The note names it, and `mms prune --all --dry-run` shows what can be removed then. An entry holds STM when its `type` is absent or `stdio` and its whole command line is one of these: `mms`, `memtomem-stm` or `memtomem-stm-proxy`, by path or with `.exe` too, in any letter case, without arguments; a Python interpreter (`python`, `python3`, `python3.12`, `pythonw`, with `.exe` too, or the one that runs this `init`) with `-m` and `memtomem_stm`, `memtomem_stm.server` or `memtomem_stm.__main__`, with or without `-P` before it; or `uv run --directory <dir> memtomem-stm`, which older releases registered (`<dir>` must not be empty or start with `-`). An STM started any other way, such as `uvx memtomem-stm` or `uv run python -m memtomem_stm`, is not recognized. Whether a `memtomem-stm` entry kept in Codex is STM is not checked.

The originals also stay when `init` keeps an STM registration, in Claude Code, `.mcp.json` or Codex, that is not shown to read the config `init` has just written: the servers were imported into that file, so no client would reach them. The entry passes when `MEMTOMEM_STM_PROXY__CONFIG_PATH` in its `env` is an absolute (or `~`) path to that file. An entry without the variable, or with an empty one, reads what its client passes on, or else `~/.memtomem/stm_proxy.json`, so it passes only when `init` wrote that default file and the variable, where `init` runs, is unset, empty or an absolute (or `~`) path to it. An entry does not pass when the path may be set in another way, in the entry or where `init` runs: a different letter case of the variable, or the `MEMTOMEM_STM_PROXY` payload. Nor does it when `args` is not a list of strings (absent or `null` is fine, except in Codex), when `memtomem_stm_proxy` appears in one of them in any letter case, when it has an `env` that is not a map of strings (absent or `null` is fine), or when the path depends on `~` and the entry sets a variable that `~` is read from, such as `HOME` or `USERPROFILE`. A Codex entry must also be readable with `codex mcp get --json` as a `stdio` one with a command and a list of string arguments. In Claude Code the same scopes must pass. `init` prints which entry to change, with the `--replace-registration` command where that repairs it, and asks no prune question. A launcher that changes the environment without naming the variable is not detected, nor are variables that Codex forwards through `env_vars`.

```bash
mms register              # interactive prompt
mms register --client json   # scripted: write .mcp.json in CWD, exit
mms register --client skip   # scripted: print manual paste hints, exit
```

#### Numbers STM cannot write

STM does not write such a number into its own proxy config either, and does not import or prune a client's entry that holds one. The message names the file or entry and the field, not the value; below `env`, `headers` or `args` it names nothing.

- **Proxy config.** A command that would rewrite `stm_proxy.json` with such a number in it exits 1 and leaves the file as it was: `add`, `remove`, `surfacing`, `tune --apply`, `gateway mode --apply`, `project route --apply`, and `prune` and `eject` when they would record their result there. It stops before it probes a server, changes a client or writes a backup of the config. Correct the field by hand, or `mms remove` the entry that holds it. An `Infinity` or `NaN` that an earlier version wrote counts too. `exposure.health_window_hours` is the one setting that accepts `Infinity`; it still works when read, but use a large number instead if `mms` is to rewrite the file.
- **Import.** `init` and `add --import` exit 1 and write nothing when a picked entry holds such a number. A copy of the server in another client that holds one does not stop the import.
- **Prune.** An entry that holds such a number is not backed up and not removed, and is reported as failed. The step to remove it by hand is still printed: keep a copy first. `prune --dry-run` does not check, so it lists the entry as planned. The backup log itself is not checked: a row is inexact when `init --replace-registration` has replaced an imported `memtomem-stm` entry that held such a number in a second client, and a number typed into the log by hand becomes `Infinity` at the next append.
- **Eject.** An entry that would be restored with such a number is refused when the plan is made, in `--dry-run` and with `--keep` too. Without `--keep`, a proxy config that could not be written back refuses the whole command before any entry is restored (`config_write_failed`); when more than one entry is to be restored, that includes such a number in any of them.

### `add`

```
Usage: mms add [OPTIONS] [NAME]

Options:
  --config TEXT                   [default: (~/.memtomem/stm_proxy.json)]
  --command TEXT                  Executable command (stdio).
  --args TEXT                     Space-separated arguments.
  --prefix TEXT                   Tool namespace (e.g. 'fs' -> tools appear
                                  as fs__read_file). Required unless
                                  --from-clients is used.
  --transport [stdio|sse|streamable_http]
                                  stdio for local processes,
                                  sse/streamable_http for remote.
                                  [default: stdio]
  --url TEXT                      Endpoint URL (SSE / HTTP).
  --env KEY=VALUE
  --header KEY=VALUE              HTTP header for sse/streamable_http
                                  transports (repeatable). Values are stored
                                  in plaintext in the config file (0600
                                  perms).
  --compression [auto|none|truncate|selective|hybrid]
                                  'auto' picks strategy per response by
                                  content type.  [default: auto]
  --max-chars INTEGER RANGE       Per-server character budget. Omitted by
                                  default so the server inherits the model-
                                  aware global budget
                                  (default_max_result_chars); pass a value to
                                  pin one.  [x>=1]
  --validate                      Probe the server (MCP initialize +
                                  list-tools) before saving; abort on
                                  failure.
  --save-unverified               With --from-clients --validate, save the
                                  entire import even if one or more probes
                                  fail. Validation is otherwise all-or-nothing.
  --timeout INTEGER RANGE         Connection timeout (seconds) when
                                  --validate is set.  [default: 10; x>=1]
  --from-clients, --import        Import additional servers interactively
                                  from existing MCP clients (Claude
                                  Desktop / Code, Cursor, project .mcp.json
                                  / .cursor/mcp.json). Reuses init's
                                  discovery + TUI flow.
                                  Skips candidates already registered.
                                  Incompatible with NAME / --prefix /
                                  --command / --args / --url / --env /
                                  --header / --transport / --compression /
                                  --max-chars.
  --all                           With --from-clients/--import: import every
                                  newly discovered server without prompting,
                                  assigning each a suggested prefix. Non-
                                  interactive even on a TTY. Mutually
                                  exclusive with --select.
  --select NAME[,NAME...]         With --from-clients/--import: import only
                                  the named discovered servers, without
                                  prompting. Repeatable and comma-separated.
                                  A name no client advertises is an error;
                                  one already registered here is skipped.
  --prune                         After a successful --import, remove the
                                  direct registrations from each source MCP
                                  client mms can write, so tools are only
                                  reachable via STM. A Cursor registration is
                                  reported with the manual edit instead. TTY
                                  callers get a (name, source)
                                  confirm prompt (default No); non-TTY
                                  callers must pass the flag explicitly.
                                  Requires --from-clients / --import.
  --allow-project-configs         Acknowledge importing MCP entries from a
                                  project-local .mcp.json or .cursor/mcp.json.
  --json                          Output as JSON for scripting.
```

Use `--validate` to catch typos and misconfigurations at registration time instead of the next time the proxy starts. Without it `add` only writes the config — bad entries are discovered later via `mms health` or when the proxy fails to spawn.

For `sse`/`streamable_http` servers that need HTTP authentication, pass `--header KEY=VALUE` (repeatable). The same headers are sent on the `--validate` / `mms health` probes and on every runtime connection, so a header-authenticated server validates with exactly the credentials it will run with. Header values are written to the config file in **plaintext** — the file is chmod `0600` best-effort, but treat it as secret-bearing; `--json` output masks the values (keys preserved). `--header` with `--transport stdio` is rejected (`header_requires_http`): the runtime would silently ignore it.

A `--prefix` already used by another registered server is rejected before anything is written (`duplicate_prefix`): the proxy's config loader refuses duplicate prefixes, so saving one would leave a config the server can't start with. The interactive flows (`mms init`, `add --from-clients`) re-prompt on a colliding prefix for the same reason.

With `--json`, stdout carries a single result document — `{"action": "add", "ok": true, "config_path": ..., "name": ..., "prefix": ..., "server": {...}, "validated": ..., "tools_reachable": ..., "warnings": [...]}` — and progress/success text is suppressed (warnings still print to stderr as well). The `server` block is redacted the same way as [`mms list --json`](#list) (all `env`/`headers` values masked). Failures keep exit 1 and emit `{"action": "add", "ok": false, "error": "<code>", "message": ...}` on stdout, where `<code>` is a stable identifier (`already_exists`, `invalid_prefix`, `prefix_too_long`, `duplicate_prefix`, `stdio_requires_command`, `url_required`, `header_requires_http`, `malformed_args`, `invalid_env`, `invalid_header`, `validation_failed`, `config_unreadable`, `config_invalid`). With `--from-clients`, `--json` requires `--all` or `--select` (see below) and emits the bulk-import shape instead — `{"action": "add", "ok": true, "mode": "from_clients", "config_path": ..., "imported": [{"name", "prefix", "source", "server", …}], "skipped": [{"name", "reason"}]  (`reason` is one of `already_registered`, `duplicate_signature`, `ambiguous_identity`), "validated": ..., "warnings": [...], "prune": null | {"pruned": [...], "failed": [...], "manual": [{"name", "source", "hint"}], "conflicts": [{"name", "source"}]}, "plugin_bypass": [...], "plugin_bypass_disables_unread": null | "no_key" | "no_config", "codex_extra_servers": [...] | null}` — with these additional failure codes for the entries it reads: `origin_too_deep` and `origin_number_unwritable` when a selected entry holds a value nested too deeply, or a [number STM cannot write](#numbers-stm-cannot-write), to be recorded (nothing is written; `names` has the entry), and `unknown_server` (its document also carries `plugin_bypass`, `plugin_bypass_disables_unread` and `codex_extra_servers`, and the stderr note says when a name it could not find belongs to a [plugin server](#claude-code-plugin-servers)). Bare `--from-clients --json` stays a usage error: a formatting flag must not turn the selection prompt into a guess about what to import.

Use `--from-clients` (alias `--import`) to bulk-pick additional servers from
the same MCP clients `mms init` scans: Claude Code's config
([which file](#which-claude-code-config-stm-reads)), project `.mcp.json`,
Cursor's `~/.cursor/mcp.json` and the checkout's `.cursor/mcp.json`,
and the OS-specific Claude Desktop config — macOS
`~/Library/Application Support/Claude/claude_desktop_config.json`, Windows
`%APPDATA%\Claude\claude_desktop_config.json`, or Linux
`~/.config/Claude/claude_desktop_config.json`. This is the post-init equivalent
of the `init` discovery step — servers already registered in this config are
filtered out by name and by the identity signature described under
[`prune`](#prune) — `(transport, command, args, env)` /
`(transport, url, headers)` — before the selection UI. Entries for STM or its LTM
server are left out as in `init`, so `--select` does not find them. `--validate` and `--timeout` work on the
selected subset.

A selected entry from a project-local file in the current checkout —
`.mcp.json` or `.cursor/mcp.json` — is refused before probing, saving, or
pruning unless `--allow-project-configs` is passed. Selecting a repository
file is not by itself consent to adopt a command supplied by that checkout.
When a Cursor project stdio entry is accepted, the saved STM entry records the
checkout root as `cwd`, so relative commands and arguments still resolve when
the globally registered proxy starts elsewhere.

Cursor entries are discovered and reported but never written: standalone
`prune` and import-time `--prune` both list them as manual-only rows carrying
the edit to make — never attempted, never a failure — and `eject` does not
accept a `cursor-*` target.
Only the Claude sources have a writer.

Bulk validation is atomic by default: if any selected server fails its probe,
none of the imported servers are written and the command exits 1
(`validation_failed`). Pass `--save-unverified` together with `--validate`
only when you intentionally want the complete selected batch saved despite
those failures; the flag never saves a partial subset.

For scripts and CI, `--all` (import everything newly discovered) or `--select
NAME[,NAME...]` (import only the named servers, repeatable and comma-separated)
replaces both prompts. Either flag makes the whole run non-interactive — even
on a TTY, and including the `--prune` confirmation, where the flag then becomes
the only way to consent. Each prefix comes from the same suggestion the
interactive flow offers as a default: the server name with non-alphanumerics
folded to `_`, plus a numeric suffix (`filesystem2`) when that collides with a
prefix already in the config, truncated if it would not fit the 64-char MCP
tool-name budget. To choose a prefix yourself, use the interactive flow or
register the server with `mms add NAME --prefix ...`. `--select` treats its two
failure modes differently: a name the scan does not find is read as a typo, so the
run exits 1 (`unknown_server`) before writing anything, while a name already
registered here is skipped with a warning and exit 0 — re-running the same
scripted import stays idempotent. That does not hold for an entry for STM or its
LTM server that an earlier version imported: the scan leaves it out, so naming it
exits 1.

To remove the original direct registrations after a successful import, pass `--prune`. On a TTY you get a `(name, source)` confirm prompt that defaults to **No** before any file edits; in non-TTY callers (CI, scripts) you must pass `--prune` explicitly — the flag never auto-fires on inferred consent. A candidate registered in more than one source client is pruned from every source `mms` can write, not just the one it was imported from — provided that source's entry really is the same server. A source holding a *different* server under the same name is reported as such and left alone (`conflicts` in `--json`), with no edit recommended, because that entry is not this server's registration. Prune failures are non-fatal: the import stays, and each failed entry prints the exact manual `claude mcp remove` or config edit to retry. A Cursor entry is not a failure — `mms` never writes those files, so it is reported separately as manual-only (under `manual` in `--json`) with the edit to make, and a run whose whole plan is manual skips the confirm prompt rather than asking consent for an action it cannot take. `--prune` without `--from-clients` is a usage error rather than a silent no-op.

The import→prune transition is reversible: every import records an `origin` provenance block per entry (the structured source plus the verbatim host entry), and every prune backs the deleted host entry up to `~/.memtomem/pruned_upstreams.json` before removing it. A Cursor source is neither backed up nor removed because it is never sent to a writer. [`mms eject`](#eject) walks the whole path back — it restores the captured host entry to where it came from (or, for a `cursor-*` origin, to a `--to` target you name) and removes the entry from STM.

> **Note**: The CLI's `--compression` flag exposes 5 of the 10 strategies. The remaining five (`extract_fields`, `schema_pruning`, `skeleton`, `progressive`, `llm_summary`) are configured by editing `stm_proxy.json` directly. See [Compression Strategies](compression.md).

### `list`

The COMPRESSION column shows the resolved server default, including global
inheritance and proxy environment overrides. Explicit tool compression overrides
are listed below the table because their strategy can differ. The SOURCE column
shows whether each upstream comes from the file, environment, or both; env-only
upstreams appear in the table when startup can parse the environment. If the
file fails validation, the table shows the env/default fallback that the server
uses and keeps the file error warning. The table removes URL userinfo, query strings,
and fragments, and hides arguments on rows supplied by the environment.
`--json` retains the raw redacted `servers` file
map and adds `effective_servers` (a safe summary of the runtime upstreams),
`server_sources`, and `effective_compression`. Each `effective_servers` entry
carries `prefix`, `transport`, `surfacing_enabled`, the server's resolved
`delivery_format` (`"legacy"` unless the server or the proxy sets
`"structured"`), and `tool_delivery_overrides`, the resolved format of each
tool that has a `tool_overrides` entry. `effective_compression` reports each server's
resolved strategy, its `global`/`server` source, and explicit tool overrides.
`server` means the server level supplied `compression`, from the file or from an
environment variable addressing that server. Override lines quote both names as
JSON strings (`"server"/"tool": strategy (tool override)`), so a `/` inside a name
stays unambiguous. A startup-invalid environment reports the strategy as unknown
and leaves `effective_servers` and `effective_compression` empty. A file error
leaves `config_valid` false but reports the env/default fallback in those fields.
`config_valid` uses
the same environment parsing and file loading as server startup; errors identify
candidate variables and validation locations/types without printing their values.
For a file validation error, the text warning points to `mms config validate`
for details; JSON `config_error` keeps only the location/type summary (#1051).
A location names fields and keys, such as a server, env variable or header name,
never their values.

```
Usage: mms list [OPTIONS]

Options:
  --config TEXT  [default: (~/.memtomem/stm_proxy.json)]
  --json         Output as JSON for scripting.
```

Prints the configured upstream servers in a table — name, prefix, transport, compression strategy, surfacing toggle, origin, config source, and the command (stdio) or URL (SSE / HTTP). This is the per-server view; [`mms status`](#status) is the config summary (#614). The SURFACING column is the visible home of the per-server [`mms surfacing`](#surfacing) toggle. `max_result_chars` deliberately has no column — the effective value is per-tool once [`mms tune --apply`](#tune) writes `tool_overrides`, so read it via `--json` or the config file. Reads the config only; does not probe connectivity (use `mms health` for that). With `--json` the output becomes `{"config_path": ..., "config_valid": ..., "config_error": ..., "servers": {...}, "effective_servers": {...}, "server_sources": {...}, "effective_compression": {...}}` for scripting; a missing config file returns `{"error": "config_not_found", "path": ...}` instead of a text fallthrough so callers can branch on shape, and a file that cannot be read or parsed returns the failure document `{"action": "list", "ok": false, "error": "config_unreadable" | "config_invalid", "message": ..., "path": ...}` with exit 1. `config_valid` / `config_error` mirror [`mms status --json`](#status), including the env overlay — a file that only validates once `MEMTOMEM_STM_PROXY__*` vars are applied reports valid here, because the warning is about what a running server does.

The ORIGIN column summarizes import provenance: `-` for entries added manually (or imported before provenance capture), `invalid` for an entry whose `origin` block is present but unreadable, otherwise the recorded source kind (`claude-user`, `claude-project`, `mcp-json`, `claude-desktop`, `cursor-user`, `cursor-project`). `invalid` is worth acting on: identity treats a broken claim as incomparable, so `mms prune` skips that entry and an import declines a same-command candidate against it. A trailing `*` marks an entry whose recorded host sources — the primary origin **and** any duplicate registrations — were all pruned: it now exists only behind STM, and [`mms eject`](#eject) can restore it. A `cursor-*` origin never reaches that state on its own, because nothing here prunes one; eject refuses those targets for the same reason. The same condition drives the [`mms remove`](#remove) hint, so the two surfaces never disagree about which entries removal would orphan. In `--json` output the `origin` block appears with `origin.original` redacted (`has_original` tells you whether one was captured) because the verbatim host entry may carry secrets. Every server's own active `env` and `headers` values are also masked (`<REDACTED>`, keys preserved) in `--json` output, since that output is routinely piped to scripts, CI logs, or issue comments.

The JSON `servers` map preserves file URL and argument values for compatibility;
treat that raw map as sensitive when writing logs or sharing output.

### `remove`

```
Usage: mms remove [OPTIONS] NAME

Options:
  --config TEXT  [default: (~/.memtomem/stm_proxy.json)]
  -y, --yes      Skip confirmation.
  --json         Output as JSON for scripting (requires --yes).
```

Removes an upstream MCP server from the proxy configuration by name. Prompts for confirmation on a TTY unless `-y` or `--yes` is passed.

With `--json`, stdout carries a single result document (`{"action": "remove", "ok": true, "config_path": ..., "name": ..., "removed": true, "warnings": [...]}`; the orphaning note below moves into `warnings`). `--json` never prompts: without `--yes` the command refuses with exit 2 and `{"error": "confirmation_required", ...}` — a formatting flag doesn't authorize a destructive write (same contract as [`mms host sync --json`](#mms-host--host-config-drift-inspection-and-sync)). Operational failures keep exit 1 with `{"error": "config_not_found" | "server_not_found" | "config_unreadable" | "config_invalid", ...}`; a broken config file is reported before the missing `--yes`.

`remove` only edits the STM config — it never touches host configs. If the entry was imported and every host original was pruned, removing it would leave the server registered **nowhere**, so the command prints a note (before the confirmation prompt) pointing at [`mms eject`](#eject), which restores the host entry instead. The hint is advisory; the removal itself is never blocked.

### Examples

```bash
# Filesystem server
mms add filesystem \
  --command npx \
  --args "-y @modelcontextprotocol/server-filesystem /home/user/projects" \
  --prefix fs

# GitHub server with env var
mms add github \
  --command npx \
  --args "-y @modelcontextprotocol/server-github" \
  --prefix gh \
  --env GITHUB_TOKEN=ghp_xxx

# SSE transport
mms add docs \
  --transport sse \
  --url https://docs.example.com/mcp \
  --prefix docs

# Validate connectivity at registration time (rejects bad entries up front)
mms add filesystem \
  --command npx \
  --args "-y @modelcontextprotocol/server-filesystem /home/user/projects" \
  --prefix fs \
  --validate

# Bulk-import servers already configured in Claude Desktop / Code / Cursor / .mcp.json
mms add --import            # or --from-clients; skips anything already registered

# Import AND prune originals from source clients
mms add --import --prune    # TTY: per-entry confirm prompt (default No)
                            # non-TTY: unconditional — pass --prune to opt in

# Scripted bulk-import: no prompts, machine-readable result
mms add --import --all --json
mms add --import --select filesystem,github

# List configured upstreams (per-server detail: prefix, transport, surfacing, origin)
mms list
mms list --json            # machine-readable: {config_path, config_valid, config_error, servers, effective_servers, …}

# Config summary (path, enabled flag, server count)
mms status

# Remove a server (STM config only)
mms remove github

# Stop proxying an imported server WITHOUT losing it: restore the captured
# host entry to where it came from (--to picks the target for a Cursor
# origin), then remove it from STM
mms eject github

# Toggle proactive surfacing for an upstream (persisted in stm_proxy.json)
mms surfacing context7 off  # `on` to re-enable; omit the state to show it

# Check upstream connectivity (probes each server)
mms health
mms health --json          # machine-readable output
mms health --timeout 5     # 5s per-server timeout (default: 10)
```

### `prune`

```
Usage: mms prune [OPTIONS] [NAMES]...

Options:
  --config TEXT  [default: (~/.memtomem/stm_proxy.json)]
  --all          Select every dual-registered upstream; sources mms cannot
                 write are reported, not pruned. Required when no NAMES given.
  -y, --yes      Skip the confirm prompt (scripts / CI / non-TTY callers).
  --dry-run      Print what would be pruned; no writes.
  --json         Output as JSON for scripting (requires --yes, or --dry-run).
```

Removes direct registrations for STM upstreams that are still registered in a source MCP client (`~/.claude.json`, `.mcp.json`, Claude Desktop). Cursor entries are reported separately as manual-only rather than planned, attempted, or failed — `mms` never writes a Cursor config, so each one that is the same server carries the manual edit to make. Claude Code entries are read from, and removed in, the [config Claude Code uses](#which-claude-code-config-stm-reads). A run whose plan is entirely manual-only rows prints them and exits 0 without asking for confirmation, unless the proxy config is one of Claude Code's own config files and a row is held because its file is the proxy config (see below); with `--json` the `--yes` requirement below still applies. Use this to collapse the dual-path state that `mms init` and `mms add --import` leave behind when you didn't opt into pruning at import time — the tools then route through STM only, picking up compression, caching, and LTM surfacing.

A registration of STM or its LTM server is not pruned, even when an earlier version imported it, and is not listed in `conflicts`. It is recognized by the names given under [`mms import`](#mms-import--populate-the-registry-from-host-configs); an `args` that is not a list of strings counts as no arguments. STM run with the interpreter `mms` itself runs on is recognized under any file name when the arguments are exactly `-m` and its module, with or without `-P` before them. Take such an upstream out of the proxy config with `mms remove`.

Scope selection is explicit by design: pass `--all` to act on every dual-registered upstream, or pass one or more `NAMES` to limit the action. Either way the run only writes the sources `mms` can write; the rest are listed as `(manual)` with the edit to make. Running `mms prune` with no arguments is a usage error rather than defaulting to "everything" — this is a destructive operation against external config files and the default should be visible.

"Dual-registered" requires both the name **and** the identity to match: the source-client entry must share the STM upstream's identity signature: transport plus command and args for stdio, transport plus URL for HTTP, and in both cases the connection settings — `env` for stdio, `headers` for HTTP. Those settings are part of it because the same command line against a different database, tenant or token is a different server (#983). They are compared in the normalized form an import produces: values are compared as strings (a host `8080` and a config `"8080"` are one setting), header *names* fold case (RFC 9110) while their values do not, environment names are compared case-sensitively, and an absent, `null` or empty block is the same as no block. Env names are case-sensitive by choice, not by platform: Windows resolves them case-insensitively, but a config file is portable and which server it names must not depend on the machine reading it, so `DB` and `db` are two settings everywhere — on Windows that costs you a prune that declines and an import that adopts a second entry, never a deletion. Two consequences worth knowing: a difference confined to an env key import strips (`LD_PRELOAD`, `PYTHONPATH` and the rest of the [dangerous set](#dangerous-env-keys)) is not a difference here, because no import would carry it either way and the verbatim host entry is still captured in the entry's `origin` at import time and appended to the prune backup log before any deletion; and an `env` or `headers` block on a *registered* entry that is present but is not a mapping is a claim that cannot be read, so `mms prune` skips that entry and an import declines a same-command candidate against it, exactly as a broken `origin` does. Only the block the transport reads counts — a stdio `headers` and an HTTP `env` are inert here as they are in the signature. The same shape in a *host* config is dropped at import normalization, as it always has been — so identity cannot see it, and that entry is held apart the same way rather than compared as one holding no block: `mms prune` skips it, an import declines it with `ambiguous_identity` (a candidate whose *name* is already registered is still reported as `already_registered`, which is checked first), `mms init` leaves it out of the servers it offers, and a same-name entry in a second client is recorded as a conflict rather than a duplicate to prune (#984). Discovery says so when it reads one, naming the field and the source but never the value. A stdio `cwd` is compared on top of that, but only where both sides state one. Host configs have no `cwd` field, so the checkout is inferred per side: a checkout-scoped source (`.mcp.json`, a Claude Code project slot, `.cursor/mcp.json`) contributes the checkout its config belongs to, and a registered upstream contributes the one recorded in its `origin`. A checkout-less source (Claude Code user scope, Claude Desktop, `~/.cursor/mcp.json`) contributes nothing and matches any `cwd` — those servers do run from wherever the client starts, and so does an entry with no `origin` block (a manual `mms add`, or an import predating provenance capture). So identical relative commands in two checkouts stay distinct: `mms prune` run from the second one leaves that checkout's unrelated entry alone. An entry whose `origin` *does* name a checkout that this build cannot resolve — a malformed block, an unrecognized source kind, or a path that is missing, relative, or not anchored where that kind anchors it — is skipped rather than pruned: a claim that cannot be read is not a claim to run anywhere. On the import side the same entry declines a same-command candidate with `ambiguous_identity` rather than importing a second copy of a server it may already proxy. Only stdio identity has a checkout; an HTTP entry is its URL wherever it was registered from, so a broken `origin` never makes one incomparable (a broken `headers` block still does). If you've edited either side to point at a different server that happens to share a name, `mms prune` skips it rather than clobbering the unrelated entry.

The same comparison decides what a *second* source client claiming a name means — the same rule, so the same limits: identity is the signature above plus `cwd`. A same-name entry whose identity matches the first source's is the same server registered twice, and every source `mms` can write is pruned so the dual path collapses. `mms prune` also compares each of them with the STM upstream, and leaves out one that is a different server from it: a user-scope entry states no checkout and so matches an upstream of any, while this checkout's own entry does not match an upstream of another. One stored entry can be read through two sources, such as a project config that is a symbolic or hard link to Claude Desktop's, or `~/.cursor/mcp.json` when `mms prune` runs from your home directory. When it matches the upstream through one of them and is a different server through the other, it is left alone: it is neither planned nor given a manual step, and when no other registration of the name remains, the name is reported as not dual-registered. (An upstream without a command or URL is matched by name alone, whatever its checkout.) A same-name entry whose identity *differs*, from the first source's or from that upstream, is a third state: it is named in the preview, in the confirm prompt and in `conflicts` under `--json`, and then left exactly as it is — not planned, not written, not backed up, and not recorded as a duplicate in the entry's `origin`. No manual edit is suggested for one either, unlike a Cursor row: there is nothing to remove, because that entry is not this server's registration. The note names the server and the source holding the other one and stops there: that row describes a server you did not ask to act on, and a host command line carries credentials in its arguments and URLs. Two caveats worth knowing: `mms init` filters out repo-local candidates before this list is built, so a `.mcp.json` entry that wins a contested name takes the conflict off `init`'s list with it (`mms add --from-clients --allow-project-configs` shows both); and when the *first* source's entry is the one that diverges from your STM upstream, the whole name is skipped, so a matching entry in a later source is not pruned either.

Your upstream definitions in `stm_proxy.json` are never modified — a prune changes source-client files, not what STM proxies. It does write one thing back: for an entry that carries an `origin` block, each source it successfully removed is stamped `pruned` there, which is what lets [`mms list`](#list) mark the entry and [`mms eject`](#eject) know what is left to restore. Failures are surfaced via non-zero exit and the exact manual fallback for each failed entry — a `claude mcp remove` command for the shell-out scopes, the config edit to make for Claude Desktop — so scripting callers can retry.

A row whose writer would edit the proxy config itself — a Claude Desktop config, a project `.mcp.json` or Claude Code's config that is the file `--config` names, directly or through a symlink or hard link — is not planned or attempted either, and neither is a row for which STM cannot tell or a project `.mcp.json` row when the current directory cannot be read. Both prune paths leave it in place, list it as manual (`manual` in `--json`) and print its step: `give the two separate files, then prune`, or the project hand-removal for an unreadable directory. That step is decided when the plan is made and is not looked up again. A host config that the writer's own checks, right before the backup-log entry and right before the removal, find to be the proxy config is reported as a `failed` row instead. When the proxy config is one of Claude Code's own config files and the plan has a row to remove or a row held this way, a real `prune` is refused as a whole before any host change, as [described above](#which-claude-code-config-stm-reads); `--dry-run` still lists the rows.

Before deleting a host entry, every prune path appends the verbatim entry (with its source and timestamp) to `~/.memtomem/pruned_upstreams.json` (mode `0600`) — backup-before-delete, so a crash mid-prune never loses the only copy. An entry with a [number STM cannot write](#numbers-stm-cannot-write) cannot be backed up exactly, so it is reported as failed and stays where it is. STM reads Claude Desktop's config again right before it removes an entry: one that is no longer the entry that was backed up, for example after an edit made while the prompt was open, is also reported as failed and stays where it is, and the row already appended holds the entry as it was first read. An edit made between that second read and the write is not detected. Claude Code's entries are removed by `claude mcp remove`, which takes a name only, so a change to one of them is not detected. The log is append-only and advisory: [`mms eject`](#eject) suggests it when an entry has no recorded origin, but never restores from it without your confirmation.

With `--json`, stdout carries a single result document: `{"action": "prune", "ok": ..., "dry_run": ..., "config_path": ..., "planned": [{"name", "source"}], "manual": [{"name", "source", "hint"}], "conflicts": [{"name", "source"}], "pruned": [...], "failed": [{"name", "source", "error", "hint"}], "plugin_bypass": [...], "plugin_bypass_disables_unread": null | "no_key" | "no_config", "codex_extra_servers": [...] | null}` — `plugin_bypass` lists the [plugin servers](#claude-code-plugin-servers) that bypass STM, which prune never touches, with the reason `/mcp` disables were not read beside it (both are also on the `not_dual_registered` failure document); `planned` contains only sources `mms` will attempt to write; `manual` contains unmanaged sources (currently Cursor), with the edit to make, a row whose writer would edit the proxy config (see above), with its step, and a Claude Code row when STM could no longer tell which file Claude Code reads its config from by the time it planned (see below); `conflicts` contains sources holding a different server under the same name, which carry no `hint` because there is no edit to recommend. Each actual `failed` row's `hint` is the exact manual removal command, except for a Claude Code row refused after planning because STM could no longer tell which config file is in use, whose `hint` says to remove it from the active config by hand, and a row whose host config is the proxy config when the hint is written, whose `hint` is the step above. A manual-only run exits 0 with `ok: true` because no planned action failed, unless it is refused as a whole as described above. `--json` never prompts: without `--yes` (or `--dry-run`) it refuses with exit 2 and `{"error": "confirmation_required", ...}`. Partial failures keep `ok: false` + exit 1, with the human diagnostics still on stderr.

```bash
mms prune --all              # remove every writable dual registration (TTY: confirm prompt)
mms prune --all --yes        # same, skip the prompt (CI / scripts)
mms prune --all --dry-run    # preview without writes
mms prune docs-langchain     # target specific upstreams
mms prune --all --yes --json # machine-readable result summary
```

### `eject`

```
Usage: mms eject [OPTIONS] NAMES...

Options:
  --config TEXT         [default: (~/.memtomem/stm_proxy.json)]
  --to TARGET           Restore target for entries without a usable, writable
                        origin (including cursor-*): claude-user | claude-
                        project[:PATH] | mcp-json[:PATH] | claude-desktop.
                        Entries with a writable recorded origin ignore this.
  --keep                Restore to the host but keep the STM entry (dual
                        registration).
  --force               Overwrite a same-name host entry whose identity
                        differs.
  --allow-argv-secrets  Permit `claude mcp add-json` shell-outs whose payload
                        carries secret-classified values (argv is visible in
                        the process list). The only override for the secret
                        gate — --yes does not bypass it.
  --accept-schema-loss  Proceed with STM removal even when the restored host
                        entry does not structurally match the original (the
                        claude CLI strips fields it does not know). Default is
                        to keep the STM entry and fail.
  --dry-run             Print the plan; no writes.
  -y, --yes             Skip the confirm prompt (scripts / CI / non-TTY
                        callers).
  --json                Output as JSON for scripting (requires --yes, or
                        --dry-run).
```

The reverse of `mms add --import --prune`: stop proxying a server **without losing it**. Imports capture an `origin` provenance block per entry in `stm_proxy.json` — the structured source (`claude-user`, `claude-project`, `mcp-json`, `claude-desktop`, `cursor-user`, `cursor-project`) plus the verbatim host entry as it existed at import time. `eject` writes that original back to where it came from — or, where that origin is one nothing here writes (`cursor-*`), to a target you name — verifies the restore by re-reading the host config, and only then removes the entry from STM. The order is the safety invariant: host write first, STM removal second — any failure leaves the server registered in at least one place (worst case dual registration, never disappearance).

`origin.original` may carry secrets (`env`, `headers`), so `mms list --json` / `mms status --json` redact it — the summary keys stay, plus `has_original` so scripts can tell a redacted block from one that never captured an original.

If automatic Claude restoration is refused because STM cannot tell which
config file or project entry Claude Code uses
([which config](#which-claude-code-config-stm-reads)), the captured restore
payload is in the local STM config at
`upstream_servers.<name>.origin.original`. Restore that entry in the active
Claude configuration and verify it before removing the STM upstream. If no
original was captured, use the upstream definition and the prune backup log
as starting points; filtered import-time fields may need to be supplied again.
Plan-time refusals print an error, not a payload-bearing manual command.

Key semantics:

- **Targets.** Entries restore to their recorded origin. Claude Code scopes go through `claude mcp add-json` (the project scope runs at the recorded project path); `.mcp.json` and Claude Desktop are direct atomic JSON edits. A `cursor-*` origin is not a target — nothing here writes a Cursor config — so those entries need an explicit `--to` naming one of the four writable kinds, and `--to cursor-user` / `--to cursor-project` are rejected outright. Entries without a usable origin (manual `mms add`, imports predating provenance capture, a vanished project directory) need an explicit `--to`. Choosing a target does not change the payload: a captured `origin.original` is still restored verbatim, whatever the destination, unless the plan refuses it (see No-clobber). Only an entry with no captured original is reconstructed, with warnings for what import-time normalization lost (filtered env keys, HTTP headers).
- **No-clobber.** A same-name entry already at the target is compared by the same identity rule [`prune`](#prune) uses — command/URL, args and `env`/`headers`: identical → idempotent skip; different or not comparable → that entry fails with a hint unless `--force` (which replaces it). When either entry has no command or URL there is no identity to compare, so the write is skipped only when the whole entry equals the restore payload. An unreadable or malformed target config — a FIFO or anything else that is not a regular file included — fails the pre-check before any host write, even with `--force`; only a genuinely missing file or entry is treated as absent. Fix the target config and retry. A truthy `type` that is not a string (`1`, `true`) on the target's same-name entry or on the captured `origin.original` is refused the same way, even with `--force`, so that original is not restored verbatim: fix that `type` by hand. A `claude-user`/`claude-project` target is the [config Claude Code uses](#which-claude-code-config-stm-reads) — under an absolute `CLAUDE_CONFIG_DIR`, `$CLAUDE_CONFIG_DIR/.claude.json` — and the project entry is the one Claude Code picks for the recorded directory; when STM cannot tell either, eject refuses before reading a host config or invoking Claude: restore manually in the active Claude configuration. Explicit `.mcp.json` and Claude Desktop targets are unaffected. Identity is the gate on *overwriting* someone else's entry; the release of the STM entry is gated separately and more strictly, by the deep-equality check below.
- **Verified release.** The STM entry is only removed once the host entry deep-equals the restore payload, compared as JSON values: `true` is not `1`, while `1` and `1.0` are the same number. The claude CLI re-serializes through its own schema and silently drops fields it doesn't know, so a clean `add-json` exit isn't proof; on mismatch the entry stays in STM (dual registration) unless you pass `--accept-schema-loss`.
- **Secret gate.** Payloads with secret-classified `env`/`headers` values (the same classifier as [`mms import`](#secret-classification)) would appear on the `claude` argv (visible in the process list). The gate applies only to entries written back through `claude mcp add-json` — the `claude-user` and `claude-project` targets; `.mcp.json` and Claude Desktop writes and idempotent skips never reach it. On a TTY you get an explicit per-entry confirmation; non-TTY callers must pass `--allow-argv-secrets`. `--yes` never bypasses this gate.
- **Failures are per-entry and non-fatal.** Each failed entry keeps its STM registration. Write-time failures print an exact manual restore command; plan-time refusals explain the failed precondition without printing the payload; the run exits 1 if anything failed. When an entry has no origin, the [prune backup log](#prune) (`~/.memtomem/pruned_upstreams.json`) is suggested as a starting point for `--to` — verify it's current first; eject never auto-adopts it.
- **`--json`.** stdout carries a single result document: `{"action": "eject", "ok": ..., "dry_run": ..., "keep": ..., "config_path": ..., "plan": [...], "restored": [...], "removed_from_stm": [...], "failed": [{"name", "error", "hint"}]}`, mirroring the human plan display per entry (`target`, `write`, `verbatim`, `warnings`, `pruned_duplicates`, `error`). The captured host original itself is never serialized into `plan` rows; each `failed` row's `hint` is the same manual restore command the terminal prints — like that stderr hint, it embeds the restore payload (secrets included), so treat failed-eject `--json` output like the config file itself. `--json` never prompts: without `--yes` (or `--dry-run`) it refuses with exit 2 and `{"error": "confirmation_required", ...}`, and the secret gate fails the entry at plan time instead of confirming (pass `--allow-argv-secrets` to proceed). A restore target that is the proxy config itself is refused at plan time too, as a `plan` row `error` with the manual step in its text; one that becomes it only after planning fails as a `failed` row. A `--to` value that is not a target, or whose path cannot be resolved (an unknown `~user`; a symlink loop, on Python 3.12), exits 2 with `{"ok": false, "error": "invalid_target", ...}`.

```bash
mms eject github                   # restore to its recorded origin, then remove from STM
mms eject github --keep            # restore but keep proxying (dual registration)
mms eject legacy --to claude-user  # no writable origin recorded: pick the target
mms eject github --dry-run         # preview the per-entry plan; no writes
```

### `surfacing`

```
Usage: mms surfacing NAME [on|off]

Options:
  --config TEXT  [default: (~/.memtomem/stm_proxy.json)]
```

Toggles `surfacing_enabled` on an upstream in `stm_proxy.json` (default `on`). With no state it prints the current value; `mms list` shows it per server (SURFACING column). A running proxy hot-reloads the change without a restart. Because the flag lives in the shared proxy config — not per-client `env` — every MCP client that proxies through this `mms` sees the same scope. When off, surfacing is skipped before the LTM search for every tool on that server (counted as `upstream_disabled` in `stm_admin(action="surfacing_stats")`). For tool-grained or cross-server glob scope, use the `MEMTOMEM_STM_SURFACING__EXCLUDE_TOOLS` env glob instead (matches `server__tool`). See [surfacing.md](surfacing.md#scoping-surfacing-per-upstream).

### `health`

```
Usage: mms health [OPTIONS]

Options:
  --config TEXT            [default: (~/.memtomem/stm_proxy.json)]
  --json                   Output as JSON for scripting.
  --timeout INTEGER RANGE  Per-server connection timeout in seconds.
                           [default: 10; x>=1]
  --names                  Also report any upstream tool whose composed
                           proxied name (`mcp__<server>__<prefix>__<tool>`)
                           would exceed the 64-char MCP limit. Useful when one
                           tool from an upstream silently went missing after
                           registration (#261).
```

Connects to each configured upstream server (MCP initialize + list-tools) and reports whether it's reachable and how many tools it exposes. The servers probed are the config file's entries with environment overrides applied (`MEMTOMEM_STM_PROXY` / `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS…`), the same map [`mms doctor`](#doctor) checks; an env-only upstream is probed too. The file must still be shaped as health reads it first: `upstream_servers` set to something other than an object (`null`, a list) exits 1 before any probe, even when the environment would supply the servers. Unlike `stm_admin(action="proxy_health")` (the MCP action), this command probes servers directly — the proxy does not need to be running. It also prints a **Surfacing Bootstrap** section that checks surfacing config, feedback DB readiness, and the configured LTM MCP server. `config_valid` / `config_error` (and the text warning) come from the same startup-aware read as [`mms status`](#status), so an environment startup rejects reports invalid here too; health still exits 0, and with no valid overlaid configuration to trust it probes the servers declared in the file. With `--config` and the standalone daemon route, the error for an unreachable daemon or an unusable discovery key (in `--json` too) builds its command around `MEMTOMEM_STM_PROXY__CONFIG_PATH` as [`mms doctor`](#doctor) does: on POSIX through `env`, giving the resolved config path to every letter-case spelling of the variable in the environment, or, when the path cannot be displayed safely, saying so in words without it; on Windows without the path.

Probe results are **staged**: a failing server's `DISCONNECTED` line names the last stage that completed (`configured → transport connected → MCP initialized → tools discovered`), so a dead binary, a broken MCP handshake, and a failing `tools/list` are distinguishable at a glance. `--json` server entries carry the additive `stage` / `failed_stage` / `transport` / `nonconforming_tools` keys next to the unchanged `connected` / `tools` / `overflowing` / `error` fields. A tool whose name falls outside the MCP tool-name grammar (`[A-Za-z0-9._-]`, 1–128 characters) is not proxied: it is left out of `tools` and `overflowing` and counted in `nonconforming_tools`, never named. A probe error names the exception type — `ConnectError`, `FileNotFoundError`, `MCPError` — and, for an HTTP error, its status (`HTTP 401 (HTTPStatusError)`); a JSON-RPC error with a reserved code also shows it (`MCPError -32602 (Invalid params)`). The exception's message is never shown: servers and SDKs quote the request URL (query string included), an argument, or part of a header back in it. To see the underlying message, run the server command or reach the endpoint directly. When the SDK rejects a server entry as invalid (a non-string `args` item, say), or a server's reply fails validation, the error names the field location and error type only — `invalid server entry: args.1 (string_type)` / `invalid server response: …` — never the rejected value. For a pass/fail verdict with next actions instead of raw connectivity detail, use [`mms doctor`](#doctor).

A stdio server's stderr is not part of the report: nothing is shown for a server that answers, and for one that fails the last 20 non-blank lines, each cut to 500 characters, go to stderr after the probe, prefixed `[<server>]` (above 1 MiB only a note is printed). This is the server's own text: secrets configured for it are redacted on a best-effort basis, so read it before you paste it into an issue. The same applies wherever `doctor`, `init` and `add` probe a server.

`--names` re-runs the same composed-name overflow check the proxy applies at boot (#261), so an operator diagnosing "one tool from server X went silently missing after registration" can answer the question without restarting STM. The flag uses the default client server name `memtomem-stm` (12 chars) for the `mcp__<client-server>__…` template; if you registered STM under a shorter alias like `mms`, set `MMS_CLIENT_SERVER_NAME=mms` so the budget calculation matches the surface name your client actually composes.

The LTM probe honors the same `--timeout` budget, supports `stdio`, `sse`, and
`streamable_http`, and requires the target server to advertise `mem_search`.
When `mem_do` is available, the version probe is best-effort and does not
decide readiness. Its launch arguments are hidden, since they routinely carry
tokens: on the direct route to a stdio server the text shows `<command> [args hidden]` (the daemon route shows `mms daemon`), and `--json` reports
`surfacing.ltm_server.args` as one `<REDACTED>` per argument.

### Additional host registrations

`doctor` reports Claude Code plugin MCP servers as a warning. `import` and
`host status`, `host scan`, and `host sync` report the same servers on stderr,
including when the registry is empty. They remain outside import and drift
reconciliation: these commands never import or remove a plugin's server.
`--from` limits the probes to the selected host where that option is available.

Set `MMS_NO_HOST_PROBE=1` to skip these optional Claude plugin and Codex MCP
listings in all the commands below, for example:

```bash
MMS_NO_HOST_PROBE=1 mms host status --json
```

This disables the additional-registration reports, not file-based discovery,
explicit host registration/removal, or the server connectivity checks in
`health` and `doctor`. It is not a global offline mode. No reported registrations
after opting out means the listings were skipped, not that every server routes
through STM.

`init`, `add --from-clients`, `prune`, `doctor`, `import`, and the host commands
also query `codex mcp list --json` in the current directory when Codex is on PATH,
unless opted out. These listings depend on the current directory. Codex can
contact configured HTTP endpoints for OAuth discovery even during a list command
(observed with Codex CLI 0.166.0 against an isolated loopback server). Read-only
registry inspection does not imply that the host CLI stays offline or leaves its
own caches untouched. Use the opt-out when those requests are unwanted.

A five-second subprocess timeout is requested. This is not an overall time
bound on POSIX or Windows: a hung launcher or descendant retaining output pipes
can keep the command waiting after the timeout. Slow discovery can also cause
the report to be unavailable; no per-server network timeout is guaranteed here.
Enabled names absent from the current command's Codex config-file scan are reported
as additional registrations. `init`, `add --from-clients`, `prune`, and `doctor`
do not scan Codex files, so they also report registrations declared in those files.
`mms import` and `mms host` do scan Codex files and exclude their declared names,
even when the transport cannot be imported (for example, URL servers). Those
URL-only entries are neither import candidates nor additional-registration reports
in the registry commands; this feature is not a complete inventory of direct host
bypasses. Codex's list has no plugin provenance field, so the report does not
attribute a registration to plugins or a particular config layer.
Inspect them in Codex before deciding to route them through STM. Only
names are reported; command arguments, URLs, environment and headers are omitted.
The report does not turn these registrations into import or prune candidates.

Codex notices go to stdout in text `init`, `add --from-clients`, and `prune`, matching the
Claude plugin notices, and otherwise to stderr. In `doctor`, a `codex_extra_servers`
WARN check appears in both the text and JSON reports. `init --json`,
`add --from-clients --json`, and `prune --json` include `codex_extra_servers`:
an array of names after a successful probe (`[]` when none), or `null` when the
probe failed, was disabled, or was unavailable. Init also uses `null` when it
never reached discovery. Add/prune failures before discovery (including config
load and write-lock errors) use the existing error envelope without this field;
their selection errors after discovery include it. Registry command JSON shapes
are unchanged. A failed probe normally emits a note on stderr and does not abort
the command. Successful `init --json` also prints the failure note to stderr;
stdout remains one JSON document with `codex_extra_servers: null`.
An empty, skipped, or failed probe adds no doctor check, so absence of a
warning is not proof that every host registration passes through STM. The
Claude plugin probe retains the scope and disable-data limitations described
[above](#claude-code-plugin-servers); `.mcpb` bundles and external manifest file
references have not been verified.

### `doctor`

```
Usage: mms doctor [OPTIONS]

Options:
  --config TEXT            [default: (~/.memtomem/stm_proxy.json)]
  --json                   Output as JSON for scripting.
  --timeout INTEGER RANGE  Per-connection probe timeout in seconds.
                           [default: 10; x>=1]
  --measure-ltm            Run five synthetic searches against an existing
                           shared daemon to refresh latency advice. A cold
                           daemon may receive one additional prime search.
```

One read-only diagnostic pass over the whole setup, designed for "I just installed this — why isn't it working?". Every check prints `PASS` / `WARN` / `FAIL`, a short cause, and — for anything that isn't a `PASS` — a `next:` line when there is an action to take: a command you can run as-is, or the edit to make by hand. **Exit code is 1 when any check FAILs; WARN-only runs exit 0.** That makes `mms doctor` the scriptable success gate for a fresh install: [`health`](#health) stays the always-exit-0 connectivity inspection, [`config validate`](#config-validate) stays the strict schema lint.

The server-shaped checks (`proxy enabled`, `server transports`, `prefixes`, `upstream: <name>`, and the `upstreams` warning) read an **env-overlaid** config rather than the file alone, so `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<NAME>__<FIELD>` servers are counted, validated and probed like file-declared ones, and an env override of a file-declared field is what gets probed. Only a config that fails the `config schema` check falls back to the raw file, since no effective snapshot exists to trust. JSON-valued vars are read the way the server reads them, so the aggregate `MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS='{…}'` and JSON leaves like `…__ARGS='["--one"]'` are decoded rather than reported as schema failures (#834). The remaining config check (`cache policy`) still reads the file as written. `compression tuning`, and the `Tuning` line of `mms status`, count the metrics database that the env-overlaid config names, which is the one `mms tune` reads; when there is no such config, because the file fails that load or the server would not start under the environment, they count nothing.

Checks, in order:

| check | reuses | FAIL / WARN when |
|---|---|---|
| `config file` | same path resolution as `status`/`health` | FAIL: file missing → `next: mms init` (short-circuits the report) |
| `config JSON` | the `config validate` parse guard | FAIL: unparseable / non-object root, `not valid UTF-8`, or `cannot read file: <Type>` such as `PermissionError` — the exception type only; a FIFO, device or directory at the path is not opened and reads as `cannot read file: OSError`. Checks that need the parsed config are then skipped |
| `Codex MCP servers` | enabled, well-formed `codex mcp list --json` entries, excluding STM self-references and reserved names; no config-file subtraction | WARN when registrations exist; read-only, names only, no import |
| `plugin MCP servers` | the same Claude Code plugin probe as `init` / `add --from-clients` / `prune` | WARN when plugin servers bypass STM; lists their runtime names and a manual routing action. No row when the probe returns no servers or fails; a failed probe prints a note to stderr, so absence of this check is not proof that no plugin servers exist |
| `config schema` | the `status`/`list`/`health` runtime read | FAIL: valid JSON, invalid schema — a running server would silently fall back to env/defaults; or an environment startup rejects, such as `MEMTOMEM_STM_PROXY='[1]'` — the server cannot start, and `next:` points at the named variables instead of `config validate`. The detail names locations (fields and keys such as server, env variable or header names), error types, or variable names, never values |
| `proxy enabled` | the shared inert-state predicate (`config validate` + the runtime load advisory) | FAIL: upstream servers configured but top-level `enabled` unset — the silent `false` default advertises none of them to clients while each server still probes green; WARN: explicitly disabled (control-only mode). Omitted when no upstreams are configured |
| `server transports` | the `add` VAL-3/VAL-4 rule | FAIL: stdio server without `command`, network server without `url` |
| `prefixes` | the shared `proxy/prefixes.py` validators the runtime load path enforces | FAIL: empty or duplicate prefixes (same wording as the server's load rejection) |
| `upstream: <name>` | the same staged probe as `health` | FAIL: probe failed — names the stage reached; a dead stdio binary gets a `command -v <cmd>` next action |
| `LLM compression` | effective global → server → tool compression inheritance | FAIL: an active `llm_summary` site has no effective `llm` block |
| `description budget: <name>` | the advertisement's own budget rule (`min(server, global[, host])` cap, `[proxied] ` prefix, convention suffix) over the tool lengths the staged probe collected | WARN: the cap would cut discovered descriptions, or the resolved compression strategy's convention suffix or a required full-metadata recovery hint cannot fit it. Names the smallest cap that would carry every description and its hint whole, and every config level below that number, since the budget is `min(server, global)` and raising one level alone stops at the next. Counts cover discovered tools minus config-hidden ones; exposure filtering can withhold more, and the reported excess is the amount over the budget, which a boundary retreat can exceed. Never FAIL — the cap is a valid choice; going unnoticed is the fault. Computed from the effective configuration, so it describes the next start, not the running proxy, and a host-side cut is a separate limit it does not measure. A PASS row carries only the verdict — `all N assessed descriptions fit whole` (hidden tools named as not counted), `all N discovered tools are hidden by configuration`, or why per-tool truncation was not assessed — with the `min(...)` levels and that scope in one clause; the full arithmetic and scope note are on WARN rows |
| `Ollama endpoint` | env-overlaid active model config + read-only `/api/tags` inventory | FAIL: endpoint timeout/error/malformed inventory, or a configured model is missing |
| `host registration` | whether Codex, Claude Code (`<host> mcp get`) or the project `.mcp.json` has a server named `memtomem-stm`; only when none does, the same sources are asked for `mms`, the shorter name the [`health --names`](#health) note suggests for composed tool names. An `mms` hit is a name match — the row shows `(a server named 'mms')` and does not check what that entry launches. Each host lookup is one subprocess that may run for `--timeout` seconds (at least 5), because `claude mcp get` starts a registered server before it answers; a host that gave no answer is not asked the second name. In `.mcp.json` a name counts only when its entry is an object | WARN: no registration under either name (next step: `mms register`); or, when nothing was found and a host lookup timed out or could not be run, that the registration could not be determined — that one names the lookup to run by hand. A registration found anywhere is a PASS even if another lookup gave no answer. A registration under any other name is not found |
| `cache policy` | the `config validate` advisory predicate | WARN: cache enabled but `tool_annotation_policy` unset (conservative default caches unclassified tools) |
| `compression tuning` | proxy metrics sample inventory: the retained MCP calls eligible for tuning, regardless of age | PASS with readiness or collection status, or with a note that it was not checked when the runtime configuration is unavailable; never writes tuning. The readiness detail names the window `mms tune` reads by default (24h), since a tool with enough retained samples can have none inside it |
| `ltm server` | the `health` LTM probe, except when doctor's build of the hook's configuration (below) selects the hook's daemon: then that daemon, looked up under that build's fingerprint. Doctor first reads Claude Code's user settings (the file `mms hook install --host claude` writes). When they hold exactly one handler `mms hook install` owns (its own command words, `"type": "command"`, no `args`, no `shell` other than Bash) and nothing else that may run STM's hook, that command's flags (`--use-daemon`/`--no-daemon`, `--surfacing-timeout-seconds`, `--daemon-timeout-seconds`, `--[no-]persist-query-text`) are applied over doctor's environment for the build, as the hook applies them: over every form that environment gives the same setting. Otherwise (no owned handler, several, a handler install does not own that may still run the hook, such as a hand-written `mms hook --host claude` or an `env MEMTOMEM_STM_…` prefix, an unreadable file, or any handler on Windows) the build reads doctor's environment alone. As in the hook, the command's `--use-daemon`/`--no-daemon`, when doctor read one, decides the route; without one, `hook.use_daemon` in that build does (true, the default — however it is set: `MEMTOMEM_STM_HOOK__USE_DAEMON`, `use_daemon` in `MEMTOMEM_STM_HOOK`, any letter case). Handlers that may run the hook are found with the look-alike test `mms hook install` uses, leaving out those `mms hook` would not run as the bridge (`--help`, a subcommand): one behind a wrapper script or spelled with shell syntax can be missed, and some that cannot run the hook (a comment, an exec-form `--help` with a quoted argument) are counted, which only falls back to doctor's environment. The build ignores `--config` and is not stopped by an invalid `MEMTOMEM_STM_PROXY*` variable, which the `env_overrides` row reports instead; the surfacing checks below read the same build. When that build rejects any other variable (a setting that does not decode or validate), this section reports the error of the build doctor makes with `--config`, which carries none of the hook command's flags. Doctor makes that build of the hook's configuration from its own environment (with the registered command's flags when it read them), not the host's, so it can fail where the hook's does not, or the reverse. With the hook's daemon off, the standalone route is probed with the `--config` view, without the hook command's settings. The detail ends with the route chosen, whether a probe ran, and what doctor chose it from (the command's options over its environment, or its environment alone and why the command was not used), naming the handler by location, never its text; it does not say why the registered hook behaves as it does. Not read: project, local and managed Claude Code settings, other hosts' hook configurations, and the host's own environment | WARN: LTM unconfigured/unreachable — **never FAIL**; only LTM-dependent features are disabled. One case is worded more narrowly: when the route is the shared daemon and no daemon answered for the settings doctor resolved, the row says only that — by default a hook asks for a daemon to be started when it finds none, and a hook or client started with other `MEMTOMEM_STM_*` settings may use a different daemon, which `mms daemon status` can list when it shares the data directory — so that WARN alone does not show surfacing is off |
| `ltm runtime profile` / `dependencies` | Core runtime-profile schema 1 | FAIL when active dense/rerank dependencies are missing or Core cannot read effective config; older Core is WARN |
| `ltm retrieval mode` | Core configured/effective search mode | FAIL on disabled or unexpected dense-to-BM25 degradation; intentional BM25-only is WARN |
| `ltm RRF boundary` | Core fusion settings and configured STM floors | PASS when the configured floor lies inside both theoretical RRF intervals; otherwise WARN with a conditional pin suggestion or a reason no pin is available. See [RRF boundary diagnostics](surfacing.md#rrf-boundary-diagnostics) for the Core requirement and assumptions |
| `ltm score scale` | feedback diagnostics | FAIL while a recent score-scale mismatch episode remains unrecovered |
| `ltm measurement` / timeout checks | daemon latency telemetry | WARN when measurement cannot run or configured surfacing/hook deadlines are too small |
| `surfacing outcomes` | daemon `latency.surface` counters | WARN when the surface series records a request that timed out, faulted after issuing a search, or never issued one, with that breakdown; healthy skips (allowlist, gate, cache) and requests refused before admission (`expired`, `busy`) are not in this population, and raw/synthetic `retrieval` traffic is not counted here — see `ltm measurement`. A daemon predating the counters WARNs asking for a restart rather than reading their absence as zero. Independent of whether there is enough data to size a timeout |
| `env overrides` | `load_env_stm_config()`: the settings sources `mms daemon start` reads, never doctor's `--config` argument, as `mms daemon start` builds and as `mms hook` builds after applying its command's options | WARN — **never FAIL** — when a build fails or only `MEMTOMEM_STM_PROXY*` breaks it (that build then drops every `MEMTOMEM_STM_PROXY*` variable and runs with proxy settings at defaults). Without the hook command below, the row reports one build, doctor's environment alone: when it fails, hook surfacing/compression pass through and the daemon cannot start. When doctor reads exactly one STM hook command `mms hook install` owns and nothing else that may run the hook (the conditions of the `ltm server` row above), it reports two builds, each with its own consequence and the variables its error implicates: that command's options over doctor's environment, as the hook builds (when it fails, a hook run with doctor's environment and those options passes surfacing/compression through; when the `ltm server` check runs, this is the build doctor decides the hook-daemon route with), and doctor's environment alone (when it fails, `mms daemon start` from that environment exits 1). The variables an error implicates are named when the error identifies them; they can include a valid variable under the failing setting, and an undecodable payload hides any later error. So the next action does not pick a culprit. When doctor's environment alone warns, it points to the variables named for that build, or, when none is named, to a value settings cannot decode. When doctor took the hook's daemon route for the command (as the `ltm server` row says) and the command's build constructs, a failing clause for doctor's environment alone names plain `mms daemon start`; and the next action names `mms daemon start --hook-command claude` too, which builds the daemon's configuration as the hook's command does. This row does not judge whether that start would succeed; the `ltm server` row reports what its probe found (an unusable discovery key, surfacing off), and a lock or a `data_dir` it cannot use still stops it. When the hook command's build warns (it fails, or ignores an invalid `MEMTOMEM_STM_PROXY*`), it points to that command's options (named by location) or the variables its build reads, then a rerun of doctor. Names the handler by location and path, never its text or values. Like the `ltm server` row, it reads doctor's environment, not the host's |
| `hook registration` | the PostToolUse handlers in Claude Code's user settings (`$CLAUDE_CONFIG_DIR/settings.json`, else `~/.claude/settings.json`), read with `mms hook`'s own options | WARN when an STM hook command lacks `--host claude` (hook compression, if enabled, then never replaces its output), does not run the hook (`--help`, a usage error, a subcommand or another leftover word; a `--host` after a leftover word is never parsed, so its host is not judged), or is not checked. Only plain words are read: in shell form every word must be one (no quotes or expansions such as `$HOME` or `~`); in exec form (`args`) every argument must be, and the executable may be any path whose last component, as written, is an STM entry point (no `=`, control characters or trailing `/`). Before the executable only `MEMTOMEM_STM_*=` assignments (shell form) or `env` with them are allowed, and `uv run --directory <dir> <entry point>` (a bare entry-point name) is the only other launcher; `python -m memtomem_stm hook` is reported as not checked. Anything else, a `shell` field other than `bash` (or any `shell` next to `args`), and the `env` launcher on Windows (Git's MSYS `env.exe`) are reported as not checked rather than guessed. On Windows, shell form is never read, even with `shell: "bash"` (Git Bash may convert path-like arguments, and without it PowerShell runs the line); those commands WARN with advice to check them by hand (install writes that form, so a correct Windows install WARNs too; exec form is still read). Elsewhere, a line with shell syntax becomes checkable when spelled as plain words, where that keeps its behavior, e.g. `/Users/me/.local/bin/mms hook --host claude` instead of `$HOME/.local/bin/mms hook --host claude`. A settings file that cannot be used is a WARN that names the reason (an unusable `CLAUDE_CONFIG_DIR`, a path that is not a regular file, valid JSON that is not an object, or otherwise only the exception type). Names locations (`hooks.PostToolUse[i].hooks[j]`), never command text. Not gated on compression being enabled, since the hook process's environment is not visible here. The `next:` line is a hand edit, not `mms hook install --host claude --apply`: install replaces only a handler in the form it writes (`memtomem-stm hook --host claude`, bare or after `uv run --directory <dir>`, with its own setting flags or none) and leaves every other STM hook line, such as `mms hook` or `NAME=value mms hook`, in place beside the handler it adds. An STM hook is recognized from the command text (in exec form, the command and its `args`) by a heuristic: it looks for an STM name (`mms`, `memtomem-stm`, `memtomem-stm-proxy`, or the module `memtomem_stm`) and a later `hook`: as whole words when the line is plain words, and anywhere in the raw text for any other line. A shell line of only plain words and quotes (up to 4,096 characters, balanced) is also matched as whole words after quote removal. A PASS (`N recognized, all passing --host claude to mms hook`) covers the recognized commands only, and a detail that reports on commands ends by saying a hook can be missed: a wrapper script whose command names neither is not counted, and neither are spellings such as `m"m"s hook # note`, `sh -c 'm"m"s hook'` and `python -mmemtomem_stm hook` (while `m"m"s hook` and `sh -c "mms hook"` are). In the other direction, a command that only mentions both words (`mms version hook`) is counted and reported as not checked. Project, local and managed settings are not read. No row when the file is absent or holds no command recognized as STM's hook |

`--json` emits a single document: `{"config_path", "status": "pass"|"warn"|"fail", "checks": [{"id", "label", "status", "detail", "next_action"}, ...]}` plus, once probing ran, the staged `servers` map (same shape as `health --json`) and the `surfacing` bootstrap payload. Active Ollama dependencies add one grouped `ollama_endpoint:<digest>` check per unique base URL (the digest covers the URL without its userinfo, query string or fragment; an endpoint that has any of those appends a digest of its own use sites, so credential-only twins stay distinct and IDs never depend on a secret); duplicate models and use sites share its single inventory request. Short-circuited runs contain only the checks that executed. Probe entries keep the shape documented above: the `description budget` check reports counts and lengths, and no advertised description text enters the document. Configuration values that commonly carry credentials are not printed: `args` values (probe validation errors name locations and error types only, and the LTM server's arguments are hidden as in [`health`](#health)), `env` and `headers` values, and URL userinfo. Probe errors cannot quote them back, since they carry no exception message (see [`health`](#health)). Identifiers you act on are shown deliberately — server names, prefixes (the `prefixes` check names each colliding prefix, since that is the value to change), commands, transports, file paths, model names, and URLs as scheme, host and path: userinfo shows as `***@`, and the query string and fragment are dropped. A URL the parser may have split wrongly — any `@` outside its authority, such as a `?`, `#` or `/` inside the userinfo, or an encoded `@` — is shown as `<unparseable url>`. That includes a legitimate `@` in a path or query (`/users/@me`), since no rule on the URL's shape can tell the two apart.

The default doctor run is passive: it performs no search or inference and changes no state. It may issue a read-only Ollama `/api/tags` GET for an active embedding or LLM-compression dependency; it never starts Ollama or pulls a model. See [Local Ollama setup](compression.md#local-ollama-setup).
`--measure-ltm` explicitly performs five synthetic searches against an already
running shared daemon (plus one prime search when cold), discards their content,
and updates daemon latency telemetry. It never starts a missing daemon and never
edits STM configuration or LTM content.

When doctor looks up the standalone daemon (the hook's daemon setting is off) and
`--config` was given, its daemon commands name that file, as
`env MEMTOMEM_STM_PROXY__CONFIG_PATH=<file> mms daemon start` (`status`, `restart`
likewise). Settings reads that variable under any letter case, so a
differently-cased spelling in doctor's environment (such as
`memtomem_stm_proxy__config_path`) is given the same file in the command too.
`env` runs the `mms` found on `PATH`, not a shell alias or function. On Windows
they say to set that variable to the file given to `--config` and do not print
the path. A bare
`mms daemon` command builds from the environment alone and can address another
daemon. The command assumes doctor's environment and working directory otherwise.
On POSIX, for a path holding characters that cannot be displayed safely, the
advice prints no path: it says, in words, to run the daemon command through
`env` with each of those spellings set to the file given to `--config`.
The `--measure-ltm` warning that no daemon route exists names no daemon
command, with or without `--config`: the hook's daemon and the standalone one
are started differently, so after the settings it suggests, it asks you to
rerun doctor, and that run's rows report the route you chose.
Without `--config` the rerun is `mms doctor --measure-ltm`; with it,
`mms doctor --measure-ltm --config <file>` (on Windows, or where it cannot
display the path safely, it says to rerun with the same `--config`). Keep
`--config` on the rerun when you gave it: the standalone daemon is built from
that file.

The surfacing bootstrap payload also carries `rrf_boundary_checks`, using the
same `id`, `label`, `status`, `detail`, `next_action` row shape as doctor checks.
The default check ID is `ltm_rrf_boundary`; enabled configured tools add
`ltm_rrf_boundary:<tool>` rows. `health --json` carries the same additive
bootstrap field; its existing exit-code behavior is unchanged. No new search
is issued for these checks.

### `status`

```
Usage: mms status [OPTIONS]

Options:
  --config TEXT  [default: (~/.memtomem/stm_proxy.json)]
  --json         Output as JSON for scripting.
```

Shows a config summary: the configuration file path, enabled flag, schema-validation warning, and the server count (with a host-pruned count when any entry exists only behind STM). Per-server detail — prefix, transport, command/URL, compression, surfacing — lives in [`mms list`](#list); `status` answers "is the proxy set up and pointed at the right config", `list` answers "what servers are behind it". (#614 — the two commands used to print near-identical output.)

`status --json` is unchanged by that split: it still carries the full redacted file `servers` map (plus `server_count`, `pruned_count`, and additive `effective_server_count` keys), so scripted consumers keep working. `enabled` reports the runtime value after environment overrides whenever startup parsing succeeds, even for a valid file. On a file error, `effective_server_count` and `enabled` describe the env/default fallback that the server uses, while `server_count` describes the file; the text output labels the fallback. If environment parsing prevents startup, `effective_server_count` is `null`, and `enabled` describes the raw file value; the text output labels a non-boolean value as invalid. Every server's `env` and `headers` values are masked (`<REDACTED>`, keys preserved); the human output never prints those fields at all, so read the on-disk config directly when a value is genuinely needed.

When the file is valid JSON but fails schema validation (the state a running server silently degrades to env/defaults on), `status`, `list`, `health`, and `doctor` print a validation location/type summary (fields and keys such as env or header names, never values) and a hint to run `mms config validate`. `status`, `list`, and `health` still exit 0; `doctor` FAILs its `config schema` check (exit 1) for both an invalid file and an environment startup rejects. All four check the server's own environment parsing before loading the file, so they also flag malformed variables the merged overlay could hide, including a malformed whole proxy environment block. A `SettingsError` lists candidate variable names, since the exception does not identify one reliably.

### `config validate`

```
Usage: mms config validate [OPTIONS]

Options:
  --config TEXT  Path to the proxy config JSON.  [default: (~/.memtomem/stm_proxy.json)]
  --json         Output as JSON for scripting.
```

Strictly validates the config file *as written* — no `MEMTOMEM_STM_PROXY__*` env overlay, since this lints the artifact you edit and commit, not the runtime composite. Reports, with non-zero exit on any of them:

- JSON parse errors and non-object roots,
- a file that cannot be read or is not valid UTF-8 (`cannot read file: …`, `not valid UTF-8: …`). This command prints the full error text, path and byte offset included; `status`, `list` and `doctor` name only the exception type,
- schema validation errors (dotted location + message, one line each),
- **unknown keys at every nesting level** (dotted paths like `upstream_servers.gh.tool_overides`). The runtime load deliberately keeps pydantic's `extra="ignore"` for forward compatibility, so a typo'd key silently vanishes there; this command is where typos fail loudly. The load path also logs one aggregated unknown-key warning per load,
- a missing file (`status: "missing"` — a strict validator with nothing to validate fails, which is what a CI gate wants).

Group/world-readable file permissions produce a warning line but exit 0 on their own. `--json` emits `{"config_path", "status": "ok"|"invalid"|"missing", "errors": [...], "unknown_keys": [...], "warnings": [...]}`.

### `stats`

```
Usage: mms stats [OPTIONS]

Options:
  --config TEXT              [default: (~/.memtomem/stm_proxy.json)]
  --tool TEXT                Filter to one upstream tool name.
  --source [mcp|hook]        Filter compression rows by provenance: 'mcp'
                             (proxied upstream tools) or 'hook' (native
                             built-in tools recorded by 'mms hook'). 'hook'
                             also omits the cache block, since only proxied
                             tools are cached.
  --all-time                 Report compression over all rows ever recorded
                             since the daily rollup was installed (retained
                             rows plus rolled-up trimmed rows), instead of
                             retained rows only. The hook status counts
                             include trimmed rows only while the status
                             rollup's triggers are this version's, its
                             table has the columns the read uses, and its
                             counts match the daily rollup for every day,
                             server and tool; otherwise they cover retained
                             rows only. Progressive delivery and
                             surfacing likewise count purged rows since
                             their rollups were installed; surfacing
                             faults keep their 7-day window. The lines on
                             what surfacing added to hook calls and to MCP
                             calls count trimmed rows while the rollup of
                             each agrees with the daily one, and are left
                             out otherwise.
  --week                     Report recorded activity for seven UTC dates including today.
  --json                     Output as JSON for scripting.
```

`mms stats --week` counts the current UTC date and the preceding six.
Each MCP tool row includes retained calls, trimmed calls from a valid daily rollup, recorded cache hits, the
initial text character difference for successful responses with known
accounting, upstream calls avoided by cache hits, and observed follow-ups
(`read_more` and `select_chunks`). A structured delivery or an older row with
unknown accounting contributes to call volume only. Text differences cover classifiable initial text, excluding follow-up text, cache hits, and trimmed buckets that mix errors or unknown measurements. Hook observations have their own section.
Retention and disabled collection can shorten coverage. Selective reads need
a selection key issued by a build recording its originating tool. A missing
store or unknown measurement displays as `n/a`. The weekly view supports
`--source`, `--tool`, `--config` and `--json`. Use `--all-time` separately.

Shows proxy compression and surfacing statistics from the persistent databases (`proxy_metrics.db` and `stm_feedback.db`). `--source mcp` limits the compression rows to proxied upstream tools, `--source hook` to native built-in tools recorded by `mms hook`; omit it to include both. The `Config` line (`config_status` in `--json`) reads `ok`, `missing` or `invalid` for the file, and `env_rejected` when the bare `MEMTOMEM_STM_PROXY` variable is rejected (not valid JSON, a JSON value other than an object or `null`, or nested too deeply), whatever the file holds: the server does not start under that environment. The numbers are still read, from the stores the other states would use. The proxy databases come from the file merged with the rest of the environment when that validates; otherwise from the settings built from the environment, or the defaults when those settings cannot be built. The surfacing-feedback database comes from those settings. When they cannot be built because of a `MEMTOMEM_STM_PROXY*` variable, a rejected block among them, it is still the one `MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH` names; it falls back to the default database when the settings cannot be built even without those variables, for example under an invalid `MEMTOMEM_STM_SURFACING__*` value. When `mms hook` records a row, it writes it to the `metrics.db_path` its own environment gives, in any form the settings read (for example `MEMTOMEM_STM_PROXY__METRICS__DB_PATH`), or to the default `~/.memtomem/proxy_metrics.db` when the field is unset there; it never takes that path from the proxy JSON this command loads, however that file is selected. A `MEMTOMEM_STM_PROXY*` variable that does not decode or validate makes the hook drop those variables and record no row at all, since the path it would fall back to may not be the configured one. This command takes the path from that JSON with its own environment applied on top (when the JSON is missing or invalid, from its environment-derived settings when they load, else the default). So when the two resolve to different files, as with a `metrics.db_path` set only in the JSON that names another file than the hook's, `--source hook` reads a database the hook is not writing to, and the hook's new rows are not in it. To use another file, set `MEMTOMEM_STM_PROXY__METRICS__DB_PATH` to the same absolute path in the host's environment, where the hook runs, and in the one that runs `mms stats`, which then takes it over the JSON's value; set for the hook only, `mms stats` still resolves its own path.

It reads these files read-only (without creating or migrating them). The totals cover only the rows still retained, not all time. `proxy_metrics` is trimmed per source (`mcp`, or `hook` for the hook rows of every host together) to `proxy.metrics.max_history` rows (default 10000), at the value of whichever process does the trimming. Writes periodically trigger a trim of the source written, at the writing process's value and in batches, so a source can exceed it. The server, when it starts with the proxy and its metrics enabled, and `mms tune`, once it opens an existing metrics file, also trim every source in that file, but each removes only the rows above the value it resolved itself, so rows above a writer's value can remain after writes stop. `mms hook` writes with the `max_history` from its environment (`MEMTOMEM_STM_PROXY__METRICS__MAX_HISTORY`, or a JSON-valued `MEMTOMEM_STM_PROXY` or `MEMTOMEM_STM_PROXY__METRICS`; default 10000) into the file its environment resolves (default `~/.memtomem/proxy_metrics.db`), not with the proxy JSON's values. When the text output prints a cap on its `Window:` line (the retained view, not `--all-time`), that number is the value `mms stats` itself resolved (the `Config` line gives the file it tried and the status described above), so the cap a source is trimmed at can be above or below it. Progressive reads older than `proxy.progressive_reads.retention_days` (default 90) are purged when the server starts with progressive-read collection enabled, and surfacing rows age out after `surfacing.stats_retention_days` (default 90; checked at server start and then opportunistically, at most hourly). When both sources are present, the compression block prints the `mcp` and `hook` ratios separately under the aggregate; a source whose rows are all structured deliveries shows no text ratio. The `hook` rows are further split by host, because a host whose hook cannot replace tool output (Codex, Cursor, Kimi) only ever adds to the denominator of the `hook` ratio: each host gets a line with its own ratio, a host that cannot replace output is marked `measured only` with no ratio, and rows that carry no host (written by 0.7.9 or earlier, or by an older `mms hook` sharing the file) are grouped as `(host not recorded)`. When the rows form a single group the lines are omitted, unless that group is a host that cannot replace output. `mms hook` records the host in the row's `server`, as `builtin:<host>` (`builtin:claude`, `builtin:codex`, …), which is what the per-tool table shows; since the daily rollup is keyed by server, the split holds under `--all-time` too. `--json` carries the split as `hook_by_host` (`null` under `--source mcp` or when the compression summary is unavailable: the metrics DB cannot be read, or `--all-time` runs before the daily rollup is installed), a list of `host`, `calls`, `original_chars`, `compressed_chars`, `saved_ratio` and `can_replace_output`. `can_replace_output` is what the host's adapter in the running version can do (`null` for an unrecorded or unknown host), not a record of whether output was replaced when the row was written: a Claude Code row from a registration without `--host claude`, or from one with hook compression off, is still labelled `claude`. Each `hook` row also records what the hook's output-compression stage decided, and under each host that can replace output a `status:` line counts its rows by that decision, each count followed by the original chars of those calls (`below_threshold 12 (8,400 chars)`): `compressed`; left alone by the gate (`below_threshold`, `already_compressed`, `host_persisted` when Claude Code had already saved the full output to a file, `retention_guard` when the result would keep less than `hook.compression.min_retention`, `budget_too_small`, `unsafe_result` for a failed, interrupted or image result); not a candidate (`disabled`, `ineligible_event`, `ineligible_tool`, `unsupported_shape`); refused because the host cannot replace output (`unsupported_host`) or because the hook was registered without `--host claude` (`replacement_not_requested`); and `error`. Rows written before the status was recorded count as `not recorded`, and a stored value outside this list as `other`. A host that cannot replace output gets no `status:` line, since its `measured only` line already says why, and neither does the `(host not recorded)` group when none of its rows recorded a status, unless some of its calls were trimmed with no status kept (`status not kept`, below). Counts of named statuses are listed largest first, then `not recorded`, then `status not kept` when there is one. Without `--all-time` these counts cover the retained rows. Under `--all-time` they also cover the trimmed rows: the status of every trimmed `hook` row is kept in a second never-pruned table, `proxy_metrics_hook_status_daily` (one row per UTC day, server, tool and status), fed by its own database trigger like the daily rollup below. Hook calls that were already in the daily rollup when the status table was created were trimmed with no status kept; they are counted once, at that point, and the line ends with `status not kept N (M chars)` for them, so the counts under `--all-time` add up to the host's calls. The chars are the stored totals of each status. Together with a `measured only` host line they let a reader subtract, from the block's first `chars:` line, the chars of calls a status rules out (`ineligible_tool`, say), for the rows the status line covers and no further: chars under `not recorded` and `status not kept` belong to no status, a host whose rows were all trimmed gets no line when the status rollup is not available, and the status rollup is checked against the daily one by calls, not by chars. With no `--source`, the hook figures can come from a read made after the first `chars:` line, so a call recorded in between can be counted in them and not in it. When the status rollup is not available — a metrics DB that no version with the status rollup has opened for writing yet (`mms stats` only reads), one whose status table is missing or lacks a column the read uses, one where either status trigger is missing or not exactly as this version creates it, or one whose status calls differ from the daily hook calls for some day, server and tool (see the `--all-time` notes below) — the counts cover the retained rows only, also under `--all-time`, where a host's status line, when one is printed, says `(retained rows)` (a host whose calls were all trimmed gets no line; `scope` in `--json` says `retained` either way). `--json` carries them as `hook_status`: `{"scope": "retained", "by_host": [{"host", "statuses": [{"status", "calls", "original_chars"}], "status_not_kept_calls", "status_not_kept_chars"}]}`, with `null` for an unrecorded host or status, an empty `by_host` when no hook row is counted, and `null` for the whole value whenever `hook_by_host` is `null`. `scope` is `all_time` when the trimmed rows are counted too, and then `status_not_kept_calls` is the number of that host's trimmed calls whose status was not kept and `status_not_kept_chars` their original chars; under `retained` both are `null`. In the per-tool table and in `by_tool` of the unfiltered `compression`, rows are grouped by server and tool across both sources, so an upstream MCP server named like a hook label shares a row with it; `--source` separates them. The **Progressive delivery** block compares the chars produced for paged responses with the chars delivered to the agent, counting every recorded read (rereads count again), and is filtered by `--tool` but not by `--source`. Because the live MCP server keeps additional in-memory counters that a separate CLI process cannot see, the numbers here reflect only what has been successfully flushed/written to disk.

In the per-tool table, an MCP row whose `SAVED%` prints as `0.0%` or below gets a `strategy:` line under it: the tool's MCP calls counted by the strategy recorded for each, for example `strategy: none 58, error 7`. It counts every MCP call behind the row, not only the ones that saved nothing, because cleaning can take a character off each call of a row that still prints `0.0%`. `not recorded` counts the calls that record no strategy and did not fail (an empty or non-text response is one case), and `error` the failed ones. The label says how the call was processed; it is not evidence that a compressor ran or that the text was unchanged. `none` is recorded alike for a tool set to `none`, a response within its token budget and one for which `auto` chose `none`, and a note under the table says so. `none→metadata_bypass` and `none→structured_bypass` (printed with `->`) are responses whose blocks are delivered without compression: text blocks with metadata (see [caching](caching.md)), and structured or non-text payloads under `delivery_format: "structured"`. Structured deliveries are not counted, as in the row's other columns. No rollup keeps the strategy, so under `--all-time` the line counts the retained rows only, says `(retained rows)`, and is missing for a tool whose rows were all trimmed. `--json` carries the counts of every MCP tool with a retained call to count, whatever it saved, as `mcp_strategies`: `{"scope": "retained", "by_tool": [{"server", "tool", "strategies": [{"strategy", "is_error", "calls"}]}]}`, where `strategy` is `null` for a failed call (`is_error` is `true`) and for one that recorded none; `mcp_strategies` is `null` under `--source hook` or when the counts could not be read. The arrow of a label is written as its JSON escape, `\u2192`.

Under the MCP figures, a `Context query supplied on N of M observed live MCP responses` line counts the retained proxied responses that record whether the call carried `_context_query`, and how many did; it is omitted when no such row is retained, under `--source hook` and under `--all-time`. `--json` carries it as `context_query` inside `compression` and inside the `mcp` and `hook` entries of `compression_by_source` (which is itself `null` when `--source` is given): `{"observed", "agent"}`, both 0 when the figure was read and no such row is retained, and `null` where the figure does not exist (a hook summary, `--all-time`) or was not read (for one, when the metrics DB cannot be opened). What counts as observed is in [Measuring whether queries arrive](compression.md#measuring-whether-queries-arrive).

Under the hook figure (the `hook` line when both sources are present, otherwise the totals), a `surfacing added` line compares the two halves of what `mms hook` prepared for those calls: the characters of surfaced context each hook row recorded (`0` when the hook had none), and the net of compression savings minus those characters over the calls that recorded it. The hook records both before it writes its output, so they describe what it prepared; what the host does with that output is not known to STM. Once the metrics DB has the column, rows written before it, or by a version without it, count as not recorded. Under `--all-time` the line also counts the trimmed rows, whose values are kept in a never-pruned table, `proxy_metrics_hook_surfacing_daily` (one row per UTC day, server and tool), fed by its own database trigger. A call without a usable value is then counted apart as `no usable value for N hook calls`: it recorded none, recorded one that is not a valid size, or was trimmed while no trigger kept it, as every call the daily rollup had already counted when the table was created was. (Calls trimmed before the daily rollup itself existed are in neither; see **Incomplete before** below.) The line is left out while that table cannot be shown to agree with the daily rollup (see the `--all-time` notes below). `--json` carries it as `hook_surfacing` in each compression summary (`recorded_calls`, `unrecorded_calls`, `adding_calls`, `added_chars`, `saved_chars`, `net_saved_chars`); it is `null` before the metrics DB has the column and, under `--all-time`, whenever the line is left out for that reason or the totals are unavailable. The `mcp` summary has no hook calls, so there it is all zeros once the column exists and the totals are available, whatever the state of that table. These are characters, not tokens.

Under the MCP figure, the same line counts successful proxied calls: the length of the memory text the surfacing engine added to each, without the blank line that joins it to the response, and `0` when it added none. An error row, a row written by a version without this, and a call whose custom engine does not report which part of its result it added are not guessed: errors are left out and the others count as not recorded. Structured deliveries get a line of their own under **Structured delivery**, with the length before JSON escaping and no net, since their sizes are accounted separately. `--json` carries both as `mcp_surfacing`: the keys of `hook_surfacing`, plus `not_kept_calls` (below; `0` for the retained rows) and `structured` with the first four of them; it is `null` before the metrics DB has the column. Under `--all-time` both lines also count the trimmed rows, kept in a never-pruned table of their own, `proxy_metrics_mcp_surfacing_daily` (per UTC day, server and tool: text calls, structured calls, and the errors, which are only counted). A call without a usable value is then worded as on the hook line (`no usable value for N MCP calls`). Successful calls the daily rollup had already counted when that table was created get a line of their own, `surfacing added: not kept for N earlier MCP calls (text or structured)`, and are the `not_kept_calls`: their values are gone, and which of them were structured is not known. All these lines are left out, and `mcp_surfacing` is `null`, while the table does not agree with the daily rollup (see the `--all-time` notes below) or the totals are unavailable; the `hook` summary has no MCP calls, so there it is all zeros under the same conditions as `hook_surfacing` in the `mcp` one. A response served from the cache is surfaced again but writes no row, so it is not in these figures; the cache block counts it (below).

`--all-time` switches the compression block, the progressive block and the surfacing counts (see the next paragraphs) to all-time totals; the surfacing fault and diagnostic lines keep their 7-day window. Every row deleted from `proxy_metrics`, by the per-source trim or by anything else, is folded into a never-pruned `proxy_metrics_daily` table (one row per UTC day, source, server and tool) by a database trigger, and all-time totals are those daily rows plus the rows still retained. Because the trigger lives in the database file, rows trimmed by an older STM version that shares the file are counted too. The rollup is installed the first time this version opens the metrics DB (the MCP server, `mms tune` or `mms hook`); until then `--all-time` reports the totals as unavailable rather than falling back to the retained rows. Rows trimmed before installation cannot be recovered: when some were, an **Incomplete before** line gives the installation time and the number of rows already lost. Which tool, source or day a lost row had is not known, so the line is printed whatever `--tool` or `--source` selects, including a selection with no rows. When that number is not recorded the line reads **Possibly incomplete before** and says an unknown number of rows may be missing (`lost_before_install` is `null`). That happens when part of the rollup — `proxy_metrics_daily`, its trigger, or one of the markers `rollup_installed_at`, `rollup_rows_lost_before_install` and `rollup_complete_from` in `metrics_meta` — was removed, renamed or changed from outside (the trigger is compared with what this version creates, and the markers with each other): rows may then have been trimmed without being rolled up, at any time. Until the schema is rebuilt, `--all-time` reports the totals as unavailable; the rebuild re-creates what is missing, records the loss as unknown, and moves the boundary to the time of that rebuild. The schema is rebuilt on the next open after the stamp is cleared (`DELETE FROM metrics_meta WHERE key = 'schema_fingerprint'`), or after an older STM version restamps the file; delete only the stamp, since the rollup markers beside it cannot be reconstructed once erased. The count is for the whole database, not the selection shown. Not detected: an older STM version that re-creates a dropped trigger, or a dropped `proxy_metrics_daily` (losing the rows it held), before this version sees the gap; a copy of the trigger under another name, which counts each trimmed row twice; edits to the daily table's definition or rows; markers rewritten consistently; and a deleted `rollup_complete_from` alone, which reads as an installation from before that marker existed (complete from its installation). `--json` names the scope in `compression_scope` (`retained` or `all_time`); in all-time mode `compression` carries a `rollup` object (`installed`, `installed_at`, `lost_before_install`, `earliest_created_at`, `incomplete_before`, `unknown_date_calls`) and its `by_tool` rows have no `tuner_calls`. To reset the history, delete the rows of both tables in one transaction, `proxy_metrics` first: `BEGIN IMMEDIATE; DELETE FROM proxy_metrics; DELETE FROM proxy_metrics_daily; COMMIT;` (the other order refills the daily table from the rows being deleted; the transaction keeps another process from writing between the two statements, where a row it records and trims would be rolled up and then deleted again, missing from both tables). Deleting a row of `proxy_metrics_daily` also deletes the hook status rows of the same day, server and tool, by a third trigger, so the same two statements reset `proxy_metrics_hook_status_daily` too (every status row with a matching daily bucket; see below for the others), on a DB that has it and on one that does not yet — as long as that trigger is in place; when the status rollup is incomplete, `mms stats` already reports the status counts over the retained rows. It also does when they do not add up to the totals: for some day, server and tool, the status calls differ from the hook calls the daily table counts, or a status trigger is not exactly as this version creates it. That happens after a trim that one of the two rollup triggers missed, and a schema rebuild does not undo it: the rebuild re-creates a missing or rewritten status trigger but leaves the status rows as they are, since they may be the only trace of a call the totals lost. The check is file-wide, so a mismatch for one tool sends every `--tool` selection to the retained rows. The reset above clears the status rows of the days, servers and tools the daily table holds; status rows it has no bucket for (left behind when `proxy_metrics_daily` was renamed and re-created) stay, and keep the status counts on the retained rows. Not detected: a status attributed wrongly, or misses that cancel out, within a day, server and tool whose count still adds up; and some edits to the status table's definition or values from outside STM — a changed key collation, or counts near the int64 limit. The surfacing sizes of trimmed hook calls follow the same rules: a trigger of their own deletes the matching row with a daily hook bucket, so the reset clears `proxy_metrics_hook_status_daily` and `proxy_metrics_hook_surfacing_daily` too, and a rebuild restores a missing or rewritten trigger and leaves the rows. Outside the `mcp` summary, `hook_surfacing` is `null` under `--all-time` when the table is missing or lacks a column the read uses, when either of its triggers is missing or not exactly as this version creates it, when a row has no daily hook bucket or two rows share one, or when its counts are not whole numbers that fit that bucket's calls; this check is file-wide too. It is weaker than the status check, because the table counts only the calls that recorded a value. Not detected: calls trimmed while its trigger was missing, which count as having no usable value; rows left behind by a reset while the reset trigger was missing, or by a trim the daily trigger missed, once later calls of the same day, server and tool make up the number; a copy of its trigger under another name, while the bucket has as many calls without a value; changes to the table's definition that leave those columns readable; and edits that keep the counts consistent. A table of that name that STM did not create is used as it is: if its columns or key do not fit, every trim fails, and if they fit, the reset deletes its matching rows. The surfacing sizes of trimmed MCP calls have a table and two triggers of the same kind: the reset clears `proxy_metrics_mcp_surfacing_daily` as well, and a rebuild restores a trigger and leaves the rows. That table counts every trimmed MCP row, errors included, so its check is as strict as the status one: outside the `hook` summary, `mcp_surfacing` is `null` when the table is missing or lacks a column the read uses, when either of its triggers is missing or not exactly as this version creates it, when for some day, server and tool its calls differ from the MCP calls the daily table counts, or when a row holds counts its trigger could not have written (a sum past the int64 limit included). A trim that one of the two triggers missed therefore keeps it `null`, also after a rebuild, until the reset; rows it has no daily bucket for outlast the reset, as status rows do. Not detected: misses that cancel out within one day, server and tool; changes to the table's definition that leave those columns readable; edits that keep the counts consistent; and a sum that passed the int64 limit and came back, which is rounded. On a database whose `source` column was declared from outside to ignore case, a call stored as `MCP` is counted only until it is trimmed. A table of that name that STM did not create is treated as for the hook sizes; a view of that name makes the open that would create the table fail, as one named `proxy_metrics_hook_status_daily` does, so no metrics are recorded until it is dropped. Do not `DROP` any of these daily tables while a trigger that writes to it exists: every trim then fails with `no such table`, rolling back the write that triggered it (and, because the next write retries that trim, nearly every write after it), and startup reconciliation fails too.

Under `--all-time` the **Progressive delivery** block counts reads that the `proxy.progressive_reads.retention_days` purge removed too. Every row deleted from `progressive_reads`, by the purge or by anything else and by any STM version sharing the file, is folded by a database trigger into a never-pruned `progressive_reads_rollup` table in the same `stm_feedback.db`, one row per response and tool, and the all-time figures merge those rows with the retained ones per response. Every figure the block prints is per response (responses, responses with follow-up reads, the chars produced for each response), so the rollup keeps its rows per response rather than per day: a response whose reads were purged in part is still counted once. That table grows by one row per purged response and tool. It is installed the first time the MCP server of this version starts with progressive-read collection enabled, before that start's purge; until then `--all-time` reports the progressive totals as unavailable. Reads purged before installation cannot be recovered: when some were, an **Incomplete before** line gives the installation time and how many reads were lost. When the count is unknown the line reads **Possibly incomplete before**. That happens when part of the rollup — its table, its trigger or a marker in `progressive_reads_meta` — was removed, renamed or changed from outside (the table and the trigger are compared with what this version creates, and the markers with each other): the next such server start re-creates it, records the loss as unknown, and moves the boundary to the time of that repair. A rollup table that was altered is renamed aside to `progressive_reads_rollup_replaced_<milliseconds>`, keeping its rows but no longer counting them. Edits that leave all of that intact — to the rollup's rows, or to markers rewritten consistently — are not detected. Neither is a change to the definition of `progressive_reads_meta` itself: if its `key` or `value` column no longer exists, reading the markers fails, and the server starts with progressive-read collection disabled (it logs `Progressive reads tracker init failed`) and `--all-time` prints the progressive block as `unreadable`, until the table's definition is restored. A size that is not a number within ±9.2e18, or a timestamp that is not a finite number, is treated the same before and after its row is purged: a delivered size adds 0, a produced size is left out of the response's maximum, and a timestamp is left out of the earliest time. `--json` names the scope in `progressive_scope` (`retained` or `all_time`), and in all-time mode `progressive` carries a `rollup` object (`installed`, `installed_at`, `lost_before_install`, `earliest_created_at`, `incomplete_before`). To reset the history, delete the rows of both tables in one transaction, `progressive_reads` first: `BEGIN IMMEDIATE; DELETE FROM progressive_reads; DELETE FROM progressive_reads_rollup; COMMIT;`. Do not `DROP` `progressive_reads_rollup` while its trigger exists: until this version's next server start with progressive-read collection enabled re-creates the table (recording the loss as unknown), every delete from `progressive_reads` fails with `no such table`; an older STM version cannot re-create it, so while its startup purge is enabled (`retention_days` above 0) that purge fails on every start and the server runs with progressive-read collection disabled (it logs `Progressive reads tracker init failed`).

Under `--all-time` the **Surfacing** block counts rows that the `surfacing.stats_retention_days` purge removed too: surfaced and withheld events, distinct tools, opportunities by decision and feedback ratings. Every row deleted from `surfacing_opportunities` or `surfacing_feedback`, and every `surfacing_events` row the block counts (arm `shown`, `withheld`, or none recorded, which counts as shown), by the purge or by anything else and by any STM version sharing the file, is folded by a database trigger (one per table) into a never-pruned `surfacing_rollup` table in the same `stm_feedback.db`, one row per kind, tool and value (shown or withheld, the gate decision, the rating), and the all-time figures add those rows to the retained ones. An event with any other arm is counted nowhere, retained or purged. A rating keeps the tool of its event: STM's purge deletes ratings before their events in every version that purges events, so `--tool` stays exact; a rating whose event was deleted first from outside STM, like an event with no tool, counts without `--tool` and under no `--tool`. The rollup is installed when this version's surfacing feedback store first opens the file — in the MCP server or the daemon, when they persist surfacing data — before that store's first purge (opening the same file for compression feedback or progressive reads does not install it); until then the block says all-time totals are unavailable instead of printing retained counts. Surfacing ids are not sequential, so rows purged before installation cannot be counted: on a file where surfacing had already written anything, a **Possibly incomplete before** line gives the installation time and says an unknown number of rows recorded before then may be missing (`lost_before_install` is `null`), whatever `--tool` selects; on a file surfacing had never written to, the loss is known to be 0 and no line is printed. The rollup counts as installed only when its table, its three triggers and its meta table `surfacing_rollup_meta` are exactly as this version creates them and the markers `rollup_installed_at`, `rollup_rows_lost_before_install` and `rollup_complete_from` are valid and consistent; anything less is repaired at the next open (a table that is not this version's is renamed aside), with the loss recorded as unknown and the boundary, which the **Possibly incomplete before** line then gives, moved to that time. A table renamed to another case (`SURFACING_ROLLUP`) is treated as not this version's and set aside. Not detected: edits that keep those definitions (an added index or trigger, edited rows, markers rewritten consistently); a view created under one of the rollup's table names; an unrelated trigger or table that takes another rollup object's name (a trigger named `surfacing_rollup`, for one, makes the repair fail and the feedback store refuse to open until it is dropped); and a surfacing source table renamed to another case (`SURFACING_EVENTS`), which `mms stats` then reads as missing, in both scopes. The **Window** line gives the date of the earliest counted surfaced event; withheld events, opportunities and ratings can be older. `--json` names the scope in `surfacing_scope` and, in all-time mode, `surfacing` carries a `rollup` object (`installed`, `installed_at`, `complete_from`, `lost_before_install`, `earliest_created_at`, `incomplete_before`). To reset the history, delete from the three tables first and then from `surfacing_rollup`, in one transaction: `BEGIN IMMEDIATE; DELETE FROM surfacing_feedback; DELETE FROM surfacing_memory_paths; DELETE FROM surfacing_opportunities; DELETE FROM surfacing_events; DELETE FROM surfacing_rollup; COMMIT;`. Never drop `surfacing_rollup` while its triggers exist: every purge, by every STM version, would then fail.

The cache block is the exception to the retained windows above: it reads `proxy_cache_daily` in the metrics DB, which is never pruned, so its totals cover everything written since that table was created (the **Coverage** line gives the date, or says the start is unknown when its marker in `metrics_meta` is missing or unreadable). Each proxy process keeps its response-cache hits, misses, unstorable misses and the characters served from cache per UTC day, server and tool in memory, and tries to write them with its next metrics row, every 30 seconds while some are waiting, and during an orderly MCP server stop; all three are best-effort, and a killed process loses the counts buffered since its last successful write (the timer runs every 30 seconds, later when the event loop is busy). The 30-second write uses a 50 ms SQLite busy timeout instead of the full one, so when another process holds the database locked it fails quickly and tries again on the next tick rather than stalling the proxy's calls while it waits. At most 1,024 day/server/tool buckets wait in memory per process: while that many are waiting, events for a new bucket are not persisted (the live `proxy_stats` counters still count them), and no later write or stop recovers them; events for a bucket already waiting still add to it. A bucket that holds only what surfacing added to hits already written gives up its place first. Only STM versions that persist these counts write them, so a DB shared with an older version under-counts. `hits` and `hit_chars` are what the cache served instead of calling upstream; `storable_hit_rate` is hits over hits plus misses that were storable (misses minus unstorable, never below zero), as `stm_admin` `proxy_stats` computes it, and `null` (text `n/a`) when there were none. A miss is counted when it happens and its unstorable outcome when the call completes, so the two can land on adjacent UTC days, and while a call is still running its miss can already be on disk without its unstorable outcome; the unstorable count is queued before the call's own metrics write, which tries to persist everything pending. `--tool` filters the cache block like the others; `--source hook` omits it (`cache` is `null` in `--json`), since only proxied tools are cached. A `surfacing added` line under `served from cache` gives the characters surfacing added to those hits, measured as for MCP calls; `--json` carries it as `surfacing` (`recorded_hits`, `unrecorded_hits`, `adding_hits`, `added_chars`), `null` until this version's MCP server, `mms tune` or `mms hook` has opened the metrics DB. It is all-time like the rest of the block. Hits served before that, by an older version, or cancelled while surfacing count as not recorded, and so do the hits of a day, server and tool whose stored surfacing counts are not valid counts or contradict its hits. To clear these counts too, stop the running proxies first (a running one would write its buffered counts back), then, if the table exists, `DELETE FROM proxy_cache_daily;`.

The surfacing block reports degraded-LTM faults separately from score-scale
diagnostics. After five consecutive non-empty searches for one upstream tool
whose best candidate remains below its active `min_score`, the proxy records a
`score_ceiling_below_min` diagnostic — and one on every further such search, so
the count reflects observations rather than episodes, like the fault counts
above it. This can indicate a single-leg/BM25-only
LTM (for example, missing embedding extras), two legs returning disjoint
candidates, or an intentionally high threshold.
The warning is advisory: inspect the LTM logs/search backend before lowering a
pinned threshold. STM never changes `min_score` in response to this diagnostic.
`--json` exposes the same signal under the additive `surfacing.diagnostics`,
`diagnostics_last_at`, and `diagnostics_window_days` fields.

When any recorded call used structured delivery, the compression block adds a
`Structured delivery:` line (calls, serialized base characters, measured MCP
bytes). Those totals are kept apart from the legacy saved ratio; `--json` carries
them as `compression.structured_delivery`. See
[Structured chunk delivery](compression.md#accounting-and-compatibility).

### `tune`

```
Usage: mms tune [OPTIONS]

Options:
  --config TEXT        [default: (~/.memtomem/stm_proxy.json)]
  --apply              Write the accepted overrides into the config (default: preview only).
  -y, --yes            Apply all recommendations without prompting (scripts / CI / non-TTY).
  --since-hours FLOAT  Analysis window over the metrics/feedback stores: greater than 0, or inf for all retained rows.  [default: 24.0]
  --tool TEXT          Filter to one upstream tool name.
  --json               Preview as JSON for scripting.
```

Runs the same analysis as the `stm_admin` MCP tool's `tuning_recommendations` action against the on-disk metrics/feedback stores (no running server needed) and renders the per-tool `tool_overrides` diff it suggests — `max_result_chars` budget changes and `compression` strategy pins, with the reason and a confidence level per tool. Budget changes are suppressed for a tool whose per-tool token budget outranks them, for a tool that inherits a server token budget under `token_estimation_mode: "unicode"` (each response there gets its own character budget, so there is no current value a suggestion could be compared against, and writing a per-tool budget clears the token budget), and for the `none` and explicitly configured `progressive` strategies, which under the default legacy delivery never read `max_result_chars` (#1042). Under `delivery_format: "structured"` a progressive tool's resolved budget caps the serialized size of its frames — the first one as an MCP result with its text JSON-escaped, before optional surfacing or indexing supplements are added, and each continuation — so whether that budget or `progressive.chunk_size` limits a frame depends on the payload. Such a tool gets a budget raise suggested only from `missing_example` feedback, never from violation or ratio statistics: an explicitly progressive call records no violations, and the ratio leaves out every call that produced a frame (#1239). The budget change suggested from `missing_example` feedback only ever raises the budget: it is not suggested when the current budget already meets it, and while that feedback dominates, the ratio-based reduction is not suggested either. Feedback-driven `compression` changes remain eligible for the suppressed tools; an AUTO pin is not, because a tool already pinned to `none` or `progressive` is not running AUTO.

The analysis reads the last `--since-hours` hours (24 by default). `mms status` and `mms doctor` count all retained MCP calls eligible for tuning, regardless of age, when they report tools as having enough samples, so a tool can qualify there and have nothing inside the window. A preview that finds nothing therefore prints the window first — `Analysed the last 24h; a larger --since-hours widens the window.` — and then `No recommendations.` The window line is left out when a recommendation was skipped, and for `--since-hours inf`, which reads all retained rows. Any other value must be greater than 0; zero, a negative number and `nan` are a usage error (exit 2).

Three modes:

- **`mms tune`** — preview only. Shows exactly what `--apply` would write, as `field: current -> recommended` lines per tool. `--json` emits the same data as `{"config_path", "since_hours", "tool_filter", "changes": [...], "skipped": [...]}` (preview only; it cannot be combined with `--apply`). `since_hours` is `null` for `--since-hours inf`. With no metrics database yet, `--json` emits that document with empty `changes` and the "nothing to tune" note on stderr, where the text mode prints the note alone. Operational failures emit `{"action": "tune", "ok": false, "error": "config_not_found" | "config_unreadable" | "config_invalid" | "store_invalid", "message": ..., "path": ...}` with exit 1; `config_invalid` here includes the typed validation of the file with the `MEMTOMEM_STM_PROXY` environment overlay applied, with the loader's location-and-type summary in `message`; `store_invalid` means SQLite could not open or read the metrics or feedback database file (`stores` lists the file(s) the failing step was reading, and `message` names the step and the exception type, not the driver's text). Under a rejected bare `MEMTOMEM_STM_PROXY` block the preview is refused before it reads the config file or opens a store, as `{"action": "tune", "ok": false, "error": "config_env_rejected", "message": ...}` with no `path` (#1596).
- **`mms tune --apply`** — interactive: pick which tools to apply (all pre-selected; set `MMS_NO_TUI=1` for plain per-tool confirm prompts), then write the accepted overrides into `upstream_servers.<server>.tool_overrides.<tool>` under the config write lock. Without a TTY this errors and points at `--yes`.
- **`mms tune --apply --yes`** — apply everything without prompting.

Before writing, the config is snapshotted to a timestamped backup next to it (`stm_proxy.json.bak-<UTC>`, mode 0600); restore is `cp <backup> <config>`. A running proxy hot-reloads the new overrides without a restart. Recommendations for upstreams that exist only in metrics (env-defined or since-renamed servers) are reported as skipped rather than written.

Unlike `mms stats`, this command opens the stores read-write to run their idempotent schema migrations (the same step the server performs at startup) — but only when the DB files already exist; a preview never creates anything.

## `mms selection replay` — offline selection evaluation

```text
Usage: mms selection replay [OPTIONS]

Options:
  --config TEXT          [default: (~/.memtomem/stm_proxy.json)]
  --log FILE             Override selection_telemetry.path.
  --dataset FILE         Override the packaged labelled v1 corpus.
  --active-only          Exclude numeric rotated log backups.
  --no-telemetry         Evaluate the fixed corpus only.
  --output-dir DIRECTORY Write private report.json and summary.md artifacts.
  --json                 Output stable JSON for scripting.
```

This read-only command checks the production JSONL schema, joins selection,
execution, and feedback records, and reports observational cohorts and outcomes.
It separately runs the current eligibility filter and BM25 ranker over a
sanitized 30-case corpus, evaluates all 35 combinations of the two existing
risk-penalty weights, and emits a safety-first configuration preview. It never
applies that preview. See [Offline Tool-Selection Evaluation](selection-evaluation.md)
for metric, split, privacy, and CI-golden details.

## `mms selection feedback` — label one recorded selection

```text
Usage: mms selection feedback [OPTIONS]

Options:
  --config TEXT           [default: (~/.memtomem/stm_proxy.json)]
  --log FILE              Selection JSONL path; overrides
                          selection_telemetry.path.
  --selection-id TEXT     Label this exact selection.
  --last                  Label the most recent labellable selection (see
                          --server/--tool).
  --server TEXT           With --last: only consider selections from this
                          upstream.
  --tool TEXT             With --last: only consider this prefixed tool name.
  --user-corrected        The user corrected this selection.
  --no-user-corrected     The user did NOT correct this selection.
  --operator-override     An operator overrode this selection.
  --no-operator-override  An operator did NOT override this selection.
  -y, --yes               Confirm the --last target without prompting
                          (required off a TTY).
  --active-only           Resolve against the active log only, excluding
                          numeric rotated backups.
  --json                  Output stable JSON for scripting.
```

The one writing command in this group, and the only producer of the selection
log's `feedback` event. It appends a label that joins an existing `selection`
by id; it never edits or rewrites existing records, and never rotates the log
(the proxy owns rotation).

Pass exactly one selector. `--selection-id` names the row — `selection_id` is
not printed by any reporting command (`mms selection replay` emits aggregates
only, never per-call identifiers), so it is read out of the JSONL itself.
`--last` resolves the most recent **labellable** selection in append order,
narrowed by `--server` / `--tool` — a row the command would refuse by id (see
`unusable_record` below) is skipped rather than chosen, so the answer can be
older than the newest line in the log — prints which selection it resolved to,
and asks for confirmation before writing, so both the inference and that
fallthrough are checked by the person making the judgement. That echo is the human surface: under `--json` the resolved
target appears only in the result document, after the write, so a scripted
`--last` passes `--yes` and reads back what it got. Because that check is the only thing standing behind an
inferred target, a non-interactive `--last` (a pipe, CI, or `--json`) is
**refused** without `--yes` — exit 2, `confirmation_required` — rather than
prompting where nobody can answer or writing unasked. Both streams decide
that: with stdout piped (`mms selection feedback --last … | jq`) stdin can
still be a terminal, while the resolved selection and the question itself
disappear into the pipe. `--selection-id` names
its target explicitly and never prompts. Values shown at the confirmation are
escaped for display: `selected_tool` is upstream-controlled, and an ANSI or
bidi sequence in it could otherwise forge the very target being confirmed.

Both labels are three-valued. `--no-user-corrected` records that the selection
was **right** — a positive example, which offline evaluation needs as much as
the negative one — while omitting both forms records nothing for that field. At
least one label is required, and passing both forms of the same label is a
usage error rather than last-flag-wins. Several labels may accumulate for one
selection; per field, a later non-null value supersedes an earlier one.

With `--json`, stdout carries `{"action": "selection-feedback", "ok": true,
"selection_id": ..., "trace_id": ..., "server": ..., "selected_tool": ...,
"user_corrected": ..., "operator_override": ..., "log": ...}`. Failures keep
exit 1 and emit `{"action": "selection-feedback", "ok": false, "error":
"<code>", "message": ...}`, where `<code>` is one of:

| code | meaning |
| --- | --- |
| `no_log` | no log segment exists in the selected scope — with `--active-only` that is the active file alone, otherwise the active file and every rotated backup |
| `not_found` / `no_match` | the selector resolved to nothing, checked *before* writing, so a typo never appends a label that joins to no selection |
| `unusable_record` | the record was found but cannot carry a label: an unsupported `schema_version` (offline replay drops those records outright, so a label on one joins nothing), no `ranker_version` for the label to inherit (replay would load the selection, but under a cohort this command would have had to invent), or two copies of the `selection_id` that disagree (replay discards that selection entirely and marks the run invalid; equal copies are fine and fold to one — equal as *records*, so `1` and `1.0` are one value while `true` and `1` are not). `--last` skips such rows and resolves to the next-most-recent labellable one; if the 64 most recent matching selections are all unlabellable for the latter two reasons it reports that here, rather than as "nothing matched". A record whose `schema_version` is unsupported is dropped by the shared reader before the window is built — the same rule replay applies — so a scope containing nothing else reports `no_match` |
| `log_rotated` | the resolved selection left the log between resolution and append; nothing was written |
| `selection_changed` | the selection is still there but is no longer the record that was confirmed — a copy carrying a different `ranker_version` / `trace_id` / server / tool landed during the confirmation. Refused rather than reconciled: which of the two the judgement was about is not something the command can decide |
| `log_busy` | the rotation lock is held (by a rotating writer or another labelling run) and could not be taken; nothing was written — re-run |
| `lock_failed` | the rotation lock file beside the log could not be opened or prepared (e.g. a writable log in a directory this user cannot write), including when something other than a regular file is already at that path (a FIFO, a device, a directory); nothing was written. Replace such a path with a regular file only after stopping every process that uses the log: a lock file swapped while one of them holds it lets old and new processes lock different files |
| `log_unreadable` | the log directory could not be listed, or a segment could not be opened or read — reported instead of `no_match`, since "I could not look there" is not "no such selection", and a segment silently skipped would promote an older row to "most recent" |
| `config_invalid` | the configured log path is unknown, by any of three routes: the config file exists but does not parse; there is no file and the `MEMTOMEM_STM_PROXY__*` overlay the operator did set fails to validate; or a bare `MEMTOMEM_STM_PROXY` was dropped entirely because it is not valid JSON or decodes to a non-null value that is not an object — that last one is reported with a config file present too, since the file then decides a path the environment was meant to override. All refuse rather than labelling whichever log is left over |
| `confirmation_required` | `--last` used non-interactively (or with `--json`) without `--yes`; exit 2, matching the CLI-wide rule that a formatting flag must not authorize a write |
| `write_failed` / `write_redacted` | no label record was written — the sink swallows write faults so a telemetry problem cannot break a proxied call, so the command checks the append outcome instead of assuming it. A write that landed short and could not be repaired leaves an unparseable fragment behind (rolling it back would mean rewinding a file the proxy appends to concurrently); readers count it as one malformed line and it joins nothing. A short write missing only its trailing newline is repaired instead and reported as a success, since the record is then complete and readable |
| `write_unconfirmed` | the label's bytes reached the log but the record could not be confirmed there — the flush proving the bytes survive a crash did not complete, or the probe for whether a rotation orphaned the file could not run. One status for both, since the operator's move is identical. Neither "written" nor "not written" is available, so the command says so — and names the row: the `--json` document carries `selection_id`, and the retry to run is `--selection-id <id>`, never another `--last`, which by then could infer a *different* selection. Re-run rather than looking to see whether the label is there — after a failed flush it is visible and still not durable. Bounded, though: each attempt appends another label, so a *persistent* storage fault turns retrying into a way to fill the log. If a second attempt does not report success, fix the fault before trying again. Repeating the label for the same selection is the accumulate-and-supersede case above |

Unlike the proxy's call-path emitters, the label is flushed to the storage
device — and its directory entry with it when the append created the log —
before the command reports success. The call path does not pay that: its
records are one sample among many, and a device flush there would be charged
to the proxied call it only accounts for.

**What the second check does and does not cover.** The window it closes is
human time: the seconds or minutes between the resolved selection being printed
and the operator answering, during which a rotation or a new copy of the id can
land. It is not a lock against the proxy's own appends, which are deliberately
lock-free — a per-record lock on the call path would be paid by every proxied
call to insure a rare event. A copy of the id landing in the moment between
that check and the append leaves a label on a selection replay then discards as
conflicting: dead weight the run reports as invalid, not a label attached to
the wrong selection.

Rotation renames every segment at once, so a scan that straddles one can miss
the newest selections — they move into a file it already passed — or resolve
one the same rotation evicts. Resolution therefore runs while holding an
advisory rotation lock (`<log>.rotate.lock`), and the target is re-checked
under it again after confirmation, since a human pause is exactly when a
rotation can land. The writer takes that lock **only when it has already
decided to rotate**, and defers rotation to its next append rather than
waiting — so the proxy's per-record append path stays lock-free and a labelling
session can never stall a proxied call.

Rotation can also destroy the file an append is *already writing to*: the
appender holds a descriptor, and rotation renames or unlinks the name it was
opened under. `max_backups: 0` unlinks immediately, and every other setting
evicts the same inode once `max_backups + 1` rotations have shifted it past the
last backup slot — a rename orphans an append just as thoroughly as an unlink,
it only takes more of them. The write then succeeds into storage no reader can
open.

The sink detects this rather than locking against it: after the write it checks
that the descriptor's inode still has a name (`st_nlink`), reporting
`write_failed` when it does not and `write_unconfirmed` when the probe itself
could not run. That is a *detector*, not a guarantee — it describes the instant
it ran, a rotation landing immediately afterwards can still evict the record,
and `st_nlink` counts any hard link rather than a name readers scan. What it
buys is that the common silent loss becomes a counted, reported one, at the cost
of one `fstat` and no lock, which is the right trade for the call path: those
records are one sample among many.

`mms selection feedback` needs a stronger statement and pays for it with the
lock it already holds. Its append, the status check, and the success report all
happen inside the rotation guard, so no rotation can run between the write and
the claim about it. What that buys is a **linearization point at the moment
success is emitted**: when the command prints `ok`, the label is in the log and
no rotation has intervened since it was written.

It is not a promise about any later instant — the guard is released as the
command returns, and a rotation immediately afterwards can evict the label like
any other record, which is what rotation is for. Nor does it bind a writer that
ignores the advisory lock; the guarantee is scoped to processes that cooperate
with it, which is every writer STM ships. The lock file is not counted as a
rotated backup.

## `mms hook` — built-in tool bridge + per-host registration

```
Usage: mms hook [OPTIONS] [COMMAND] [ARGS]...

Commands:
  install    Register STM's PostToolUse hook in a host's config.
  uninstall  Remove STM's PostToolUse hook from a host's config.
```

Bare `mms hook` (no subcommand) is the **runtime bridge**: it reads a host's
`PostToolUse` hook payload from stdin and prints a hook response. Supported
Claude and approved Codex hooks add LTM surfacing through `additionalContext`
for read-like built-ins (`Read`/`Grep`/`Glob`/`Bash` and their per-host
equivalents). Bash stdout compression is separate, Claude-only, requires Claude
Code 2.1.121+, and is opt-in via
`MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED=1`, returning `updatedToolOutput` while
preserving stderr, exit status, interruption state, and image markers. It runs
only when the registration passes `--host claude`: under `auto` the hook never
replaces output, and on a call routed to the Claude adapter that compression
would have attempted it reports that through `systemMessage` and stderr instead.

Runtime `--host TEXT` selects the adapter; `auto` (the default) recognizes
Cursor and Kimi shapes and a non-empty Codex `turn_id`. A payload that remains
Claude/Codex-ambiguous falls back to Claude. An unrecognized or bare value
warns and falls back to auto-detection instead of
exiting with a usage error, because a host treats non-zero hook exits as a
block. The operator-facing install/uninstall subcommands keep the strict
`[claude|codex|cursor|kimi]` choice. Per-host registration writes an explicit
host. The hook always exits `0` and emits `{}` (or empty stdout) on malformed
input, timeout, disabled surfacing, or internal errors. By default it uses the
local daemon path; pass `--no-daemon` for the legacy cold in-process path. A
command with neither `--use-daemon` nor `--no-daemon` follows `hook.use_daemon`
instead, in any form the settings read (`MEMTOMEM_STM_HOOK__USE_DAEMON=0`, or
`use_daemon` in `MEMTOMEM_STM_HOOK`). The daemon choice, both deadlines and query-text persistence
can also arrive as the runtime flags `install` writes into the host command;
see [the hook CLI reference](reference/cli-hooks.md#mms-hook) for the list.
The hook applies the flags while it builds its settings, over everything the
environment gives the same field, and leaves its environment as it is. So
neither another spelling of the variable
(`memtomem_stm_surfacing__timeout_seconds`), nor the field repeated under
another letter case in the block's JSON
(`MEMTOMEM_STM_SURFACING='{"timeout_seconds": 1, "TIMEOUT_SECONDS": 9}'`),
nor a `null` block (`MEMTOMEM_STM_SURFACING=null`) outranks a flag; a block
that is not a JSON object (`MEMTOMEM_STM_SURFACING=[]`) still fails the
build. A daemon the hook spawns receives the flags in its own environment,
as `MEMTOMEM_STM_HOOK_FLAGS`, which only `mms daemon run --detached` reads.
A value that is not a JSON object of the flags' variables with string values
ends that run with exit 1 and a stderr line naming the variable; a daemon the
hook spawns has its stderr discarded, so the line shows only in a run started
by hand. An MCP server
registration that `mms register` or `mms init` writes carries its policy the
same way: as `MEMTOMEM_STM_SERVER_FLAGS`, a JSON object of its three
variables, which the server applies over another spelling of the variable,
a case variant of the field in the block's JSON and a `null` block, so the
server and the hook with the same policy read the same values for it. The
registration also keeps the three as plain variables for older releases;
they are outranked, so editing one of them alone changes nothing. A
registration written before this carries only the plain variables, which
those environment forms can still outrank. The route is not affected either
way: an explicit `--use-daemon` or `--no-daemon` decides it directly.

### `install` / `uninstall` — per-host registration

`mms hook install --host <name>` writes STM's `PostToolUse` hook block into the
host's own config so the host fires `memtomem-stm hook --host <name>` (behind
`uv run --directory <dir>` in a project that uses STM) after each built-in tool
call. `uninstall` removes it.

| host     | config file               | format |
| -------- | ------------------------- | ------ |
| `claude` | `$CLAUDE_CONFIG_DIR/settings.json`, otherwise `~/.claude/settings.json` | JSON   |
| `cursor` | `~/.cursor/hooks.json`    | JSON   |
| `kimi`   | `$KIMI_CODE_HOME/config.toml`, otherwise `~/.kimi-code/config.toml` | TOML |
| `codex`  | `$CODEX_HOME/config.toml`, otherwise `~/.codex/config.toml` | TOML   |

A home variable is used only when it is an absolute path with no `.` or `..`
component; an empty `CODEX_HOME` counts as unset, as it does for Codex. For any
other value (empty `CLAUDE_CONFIG_DIR` or `KIMI_CODE_HOME`, relative, a literal
`~`, or a `.`/`..` component) `install` and `uninstall` exit with an error
naming the variable. A relative value, and an empty `CLAUDE_CONFIG_DIR` or
`KIMI_CODE_HOME`, is resolved against the host's own working directory, which
STM does not know; a `..` can name a different
directory for the host than for STM (Kimi Code and Claude Code join it
lexically, the filesystem resolves it through symlinks).

```
Usage: mms hook install [OPTIONS]

Options:
  --host [claude|codex|cursor|kimi]
                                  Host whose hook config to register STM's
                                  PostToolUse hook in.  [required]
  --apply                         Write the change (default: dry-run preview).
                                  Backs up any prior file to <path>.bak
                                  (.bak.1, … if one already exists).
  --surfacing-timeout SECONDS     Pin the LTM search deadline in the installed
                                  hook command. A positive, finite number that
                                  stays finite when written there.  [x>0.0]
  --daemon                        Install an explicit shared-daemon route.
  --no-daemon                     Install an explicit cold/in-process route.
  --inherit-runtime-env           Do not serialize daemon, timeout, or query-
                                  persistence settings.
```

A JSON hook config (Claude Code, Cursor) that holds a number beyond the range of
a float, or a `NaN` or `Infinity` literal, is not rewritten: install and
uninstall exit 1, with or without `--apply`, when the file as they would write
it still holds such a number, and exit 0 as before when they would not change
the file. See [`register`](#register).

Install and uninstall manage the handlers `mms hook install` writes, and no
others. A handler is install's own when all three hold:

- **Place.** It is where install writes for that host:
  `hooks.PostToolUse[i].hooks[j]` (Claude Code, Codex), `hooks.postToolUse[i]`
  (Cursor), or a `[[hooks]]` entry whose `event` is `PostToolUse` (Kimi). A
  Kimi entry on another event is not install's.
- **Fields.** For Claude Code and Codex, `type` is `command` and there is no
  `args` key. For Claude Code, there is also no `shell` key, or it is exactly
  `"bash"`: install writes a POSIX line, and `"shell": "powershell"` has
  PowerShell read it. A handler with any other `shell` value, `null`
  included, is left in place, and named as a look-alike when its command
  looks like STM's hook. Codex's `shell` key is not read. Other
  fields, such as a timeout or a status message, do not matter and are kept
  when the handler is updated.
- **Text.** The `command` is `memtomem-stm hook --host <that host>`, alone or
  after `uv run --directory <absolute dir>`, followed by nothing or by the six
  runtime-setting words in the order install writes them. It is spelled as
  install spells it: single spaces, and the directory quoted only where and
  how Python's `shlex.join` quotes it.

Every command a release of `mms hook install` has written has this form.
Nothing else does: `mms hook --host claude` (another entry-point name; this is
the manual registration), a path to the executable, an `env` or `NAME=value`
prefix, a quoted name (`"memtomem-stm" hook …`) or a directory quoted another way
(`--directory "/a b"`), flags added, left out or in
another order, another host's `--host`, a relative `--directory`, a trailing
`# comment`. Whether such a line would run STM's hook is not asked. No shell
is modelled, so the answer is the same on every platform.

The merge is idempotent: the handler install owns is updated in place instead
of adding another. Install keeps the daemon, timeout and query-text settings
of the handler it updates. They are read from its setting words the way
`mms hook` applies them: a deadline that is not a positive finite number is
not kept, and the daemon deadline is at least one second above a usable
surfacing deadline. No setting is read from an environment prefix, or from a
handler install does not own. Claude Code and Codex also fold any further
handlers install owns into the one it updates; Cursor and Kimi update the
first one and leave the rest as they are.

Before Claude Code or Codex folds two or more owned handlers, install reads
the settings of each, the same way, and compares them, before the new
command is built. When they differ in a setting install would carry over
from the first one, install refuses: it exits non-zero, with or without
`--apply`, and leaves the config as it was with no backup (an `--apply` can
still create the hook-host lock file). The error names the handlers'
locations and the settings they differ in, never their values. A setting an
option sets is not carried over, so `--daemon` / `--no-daemon` and
`--surfacing-timeout` resolve a difference in that setting; the daemon
deadline and query-text settings have no such option. Because the daemon
deadline is read as at least one second above the surfacing deadline, two
handlers that differ only in surfacing deadline can differ in daemon
deadline too. A handler without setting words, which 0.1.29–0.1.38 and
`--inherit-runtime-env` write, inherits every setting, so it differs from
any handler with them even when the values in effect would match.
`--inherit-runtime-env` carries nothing over: it folds them into one handler
without setting words. Otherwise, remove all but one handler by hand and
re-run.

Install writes a deadline only when the hook will keep it: written the way
install writes it, it must read back as a positive finite number. A
`--surfacing-timeout` that does not (`inf`, `nan`, or a value so large that
its 15-digit spelling reads back as infinity, such as
`1.7976931348623157e308`) is a usage error. A deadline resolved from STM's
configuration that does not (such a large
`MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS` or
`MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS`) stops install the same way a
conflict does: non-zero exit, config left as it was, no backup.
The error names the setting and its variable, never the value, and offers
`--surfacing-timeout` (for the surfacing deadline) or `--inherit-runtime-env`.
`inf` itself is not valid configuration for either setting: install reports
it as an invalid `MEMTOMEM_STM_*` value, even beside `--surfacing-timeout`,
and the variable has to be corrected or unset first. `--inherit-runtime-env`
reads neither setting and installs; the hook then fails its build only if
the invalid value is still in the environment it runs in.
A handler releases wrote with such a deadline is still install's own; its
deadline is not carried over, so re-installing replaces it.

`uninstall` removes every handler install owns, prunes the emptied
containers, and leaves other hooks untouched.

A handler that looks like STM's hook but is not install's, such as
`mms hook --host claude` or `MEMTOMEM_STM_HOOK__COMPRESSION__ENABLED=1 mms
hook`, is left in place by both commands. They print its location (in the
written file after an `--apply` that writes, otherwise in the current file),
never its text. Install adds its own handler beside it, and its preview names
the location above the block it would write, so the second registration is
not silent; remove the old handler by hand if it should not stay registered.
Both commands look where install itself writes in that host's config file
(`PostToolUse` for Claude Code and Codex, `postToolUse` for Cursor) and at
every entry for Kimi. "Looks like" is the test `mms doctor` uses for its
`hook registration` row, plus the line's own words for a name spelled so that
test misses it (`m"m"s hook`). An uninstall that only prunes empty hook containers (an
empty matcher group, event list or `hooks` section) says so instead of
reporting a removal.
Both **default to a dry-run preview**; pass `--apply` to write,
which first backs up any existing file to `<path>.bak` (or `<path>.bak.1`, `.bak.2`,
… if one already exists, so a second apply never clobbers the first backup). A
config that exists but does not parse is refused, never overwritten. TOML hosts
(`codex`, `kimi`) are re-serialized, so comments/formatting in `config.toml` are
not preserved (JSON has no comments) — the original-preserving `.bak` backup is
the safety net.

Native hooks are PostToolUse observers, not full MCP proxies: they do not add
proxy response caching, upstream retries, progressive delivery, or general MCP
routing. Codex's official PostToolUse contract supports `additionalContext`,
but STM limits Codex surfacing to read-like `Bash`; `apply_patch` remains
metrics-only and output replacement/compression remains Claude-only. Codex
requires approving the hook via `/hooks`. Claude Code 2.1.121+ is required for
the output-replacement path; Claude `--bare` and `--safe-mode` can intentionally
bypass installed hooks/MCP. Cursor and Kimi are metrics-only. Current Kimi
installs use `~/.kimi-code/config.toml` (or `$KIMI_CODE_HOME/config.toml`) and
current native tool names such as `Read`, `Grep`, `Glob`, and `Bash` are
recognized.

## `mms daemon` — warm surfacing process

`mms daemon` keeps an LTM connection warm for `mms hook` and opt-in standalone
surfacing (`MEMTOMEM_STM_SURFACING__USE_DAEMON=true`). This lets concurrent
agents share one LTM child per matching configuration.

```
Usage: mms daemon [OPTIONS] COMMAND [ARGS]...

Commands:
  start    Spawn the daemon detached if one is not already running.
  status   Report pid/port/uptime/LTM warmth; accepts --json.
  restart  Stop this config's daemon, then start a fresh one.
  stop     Ask a running daemon to shut down gracefully (--all also stops
           daemons under other config fingerprints).
  run      Run the long-lived daemon server loop.
```

`mms daemon run` accepts `--foreground` and `--detached`; normal users should
prefer `start`, while service wrappers can choose the explicit run mode.
`start` exits 1 if the detached process does not become ready. `stop` reports
success only after the shutdown acknowledgement is followed by confirmed
removal of the daemon's handshake — the record teardown deletes last, after
closing the listener and stopping the engine and LTM child, so its absence
means the whole teardown finished. An accepted request whose teardown is still
running exits 1 instead of claiming the daemon has stopped, as does one whose
handshake is still present but unreadable. `stop` reports "no running daemon"
only when there is really no handshake for this config — a record it cannot
parse could belong to a daemon that declined the graceful shutdown, so it
exits 1 and points at `status` rather than inviting a replacement. With no
handshake at all, `stop` still checks the config's lifetime lock: a daemon
holds it from before it publishes its handshake until after its teardown
removed it, so a held lock means one is starting or finishing, and `stop`
waits up to 5 seconds for the lock to be released before it says "no running
daemon", exiting 1 if it is not. When the
graceful request is declined but the endpoint still accepts a connection,
`stop` sends the recorded pid SIGTERM and waits for the same handshake removal,
exiting 1 if teardown has not finished within 5 seconds or the pid cannot be
signalled; on Windows, which has no such fallback, it exits 1 straight away.
A handshake whose endpoint no longer accepts is stale only when no daemon holds
the lock: a daemon shutting down on its own closes its listener before its
teardown finishes. So `stop` waits up to 5 seconds for the lock. Once it is
free, a handshake the daemon removed reports `daemon stopped`; one still there
is removed while `stop` holds the lock, so a daemon starting at that moment
cannot publish in between, and reported as "no responsive daemon pid=N;
cleaned stale handshake" (exit 0). If the lock is still held, or cannot be
checked, `stop` keeps the handshake and exits 1.

`mms daemon status` reports this config's daemon as `running` (it answered a
ping), `stale` (a handshake but no answer; `--json` adds `lock`: `held` means it
is starting or shutting down, `free` that the record is left over, `unknown`
that the lock could not be checked), `starting` (no handshake yet, lock held),
`unknown` (no handshake, lock could not be checked) or `stopped`.

`restart` runs `stop`, then waits up to 5 seconds for the config's lifetime lock
to be free before it starts a replacement, and exits 1 without starting one if
the lock is still held ("previous daemon still shutting down") or could not be
checked ("could not check the previous daemon's lock").

`start`, `stop`, `status` and `restart` accept `--hook-command claude`, which
builds the daemon's configuration the way the STM hook command that
`mms hook install --host claude` wrote in Claude Code's user settings does.
The hook applies its options (`--surfacing-timeout-seconds`,
`--[no-]persist-query-text`, …) while it builds its settings, and a daemon
it spawns receives them at launch. Two of them enter the daemon's
fingerprint, so a bare command run from a shell can address a daemon other
than the hook's (a default install writes `--no-persist-query-text`). With
the option, the command applies the same options the same way for its run,
and a daemon `start` launches receives them too. So when `mms doctor`
takes the hook's daemon route for that command, the option acts on the daemon
doctor probed, and doctor names it in its advice for that daemon. `status` then
reports whether the hook uses the daemon from the command's
`--use-daemon`/`--no-daemon` when it has one, since the hook routes on that
flag. No message of such a run suggests `stop --all`, which targets every
accepting daemon under `data_dir`, the hook's own included: `status` lists
daemons under other configurations without the cleanup hint, and `stop` names
no `stop --all` way out of an unusable discovery key. The command
exits 1 without acting when the settings hold no STM hook command that install
owns, more than one, or one that may run the hook but could not be read, when
the settings cannot be read, and on Windows, where hook commands are not read.
Everything else still comes from the shell's environment: when Claude Code
runs the hook with a different environment or working directory, or a
`uv run --directory` launcher selects another STM version, the hook can use a
different daemon.

Daemons are keyed by config, so `start`/`stop`/`restart` for one config never
touch a daemon serving another config. `mms daemon status` lists every live
daemon under a different config fingerprint, and a different fingerprint does
not mean the daemon is stale. Processes on one machine can run with different
`MEMTOMEM_STM_*` environments — an MCP client's server entry and the shell or
hook, say — and each keeps its own daemon. So `status` labels each one with
whether it can outlive the processes using it. The label does not say whether
anything uses it now:

- `exits after 900s idle` — it shuts itself down once nothing has used it for
  that long. Nothing to do: unused, it goes away by itself, and stopping one
  that an STM process still uses may only make that process start another.
- `never exits when idle` — `daemon.idle_timeout_seconds` is `0` (or `inf`).
  After a config change or a `PROTOCOL_VERSION` bump (folded into the key),
  such a daemon can keep running when nothing uses its fingerprint any more.
- `idle timeout unknown` — the handshake does not say, usually because an
  earlier build that did not publish it started the daemon.

A daemon whose endpoint no longer accepts but whose lifetime lock is held is
listed too, labelled `not accepting; lock held — starting or shutting down`
(or `handshake unreadable; …` with `pid=?` when its record cannot be parsed,
and `lock could not be checked` when the lock file cannot be opened). So is
one with no handshake at all: a daemon holds its lock from before it publishes
its handshake until after its teardown has removed it, and for those two
stretches it is listed as `pid=?` with `no handshake; lock held — starting or
shutting down`. It is found by its lock file (`stm-daemon-<fingerprint>.lock`).
Lock files are never removed, so most of them belong to daemons long gone; one
is listed only when its lock is held, or could not be checked. Testing a lock
means taking it for an instant, which another `status` or a hook deciding
whether to spawn a daemon does to the same file. So for a fingerprint with no
handshake, a lock found held is looked at again in up to three more rounds,
each after a 20 ms pause shared by every such lock, and it is listed as held
only if it is still held on the last of them; one found free on the way is
dropped, and one that turns out not to be checkable is listed as that. With no
such lock found held there is no pause. A fingerprint that has a handshake is
looked at once. Such a list is never headed "running", and never answered with
"nothing to stop".

Looking at another fingerprint's lock creates nothing: `status` and
`stop --all` open only a lock file that is already there. A lock file that has
been deleted counts as free; one that is a link to nothing, or sits under a
directory that no longer resolves, counts as `lock could not be checked`, and so
does every lock file on a filesystem that does not support file locking. (On
Windows, opening an existing lock file that is empty tries to write one byte
to it, and leaves it empty when another process has that byte locked.)

Only `never exits when idle`, `idle timeout unknown` and those entries get the
warning and the cleanup hint: if no running STM
process uses them, `mms daemon stop --all` SIGTERMs them — and every other
daemon in the list, so it stays opt-in — then waits up to 5 seconds, shared
across all of them, for each to remove its handshake, and exits 1 if any did
not or could not be signalled. A listed daemon that is not accepting is never
signalled — its lock shows that some process owns the fingerprint, not that the
recorded pid does — so `stop --all` waits on the same budget for its lock to be
released instead, and exits 1 if it is not; the same goes for one that closes
its listener between the listing and the signal. One that was starting rather
than stopping keeps its lock and may begin accepting during the wait; it is
still not signalled, so `stop --all` exits 1 and a second run reaches it. On Windows `stop --all` cannot
signal by pid, so it exits 1 when any listed daemon is accepting, still waits on
the others, and the hint names Task Manager instead. In `status --json`, each `foreign`
entry carries `idle_shutdown_seconds` (a number, or `null` when there is none or
it is unknown), `exits_when_idle` (`true`, `false`, or `null` when unknown),
`listening` (`true` when its endpoint accepts), and `lock` (`"held"` or
`"unknown"` for one that does not accept, `null` when not checked); an entry
whose record is unreadable also has `handshake_unreadable: true` and `null`
pid, host and port, and one with no handshake has `handshake_absent: true` and
the same `null` fields.
A fingerprint in these listings is read from a file name in `data_dir`. Text
output shows it escaped for display — a control or bidirectional-formatting
character, or a byte that is not valid UTF-8, appears as `\uXXXX` — and
`--json` carries it as found, encoded by JSON.
When `data_dir` exists but cannot be listed (no read permission, say), the
daemons under other configs are unknown rather than absent: `status` prints a
warning naming the error class instead of a list, `status --json` reports
`"foreign": null` with `"foreign_error"` set to that class (e.g.
`"PermissionError"`), and `stop --all` exits 1 without stopping any of them. A
`data_dir` that does not exist still counts as none.
Foreign daemon detection combines process liveness with a protocol-neutral TCP
connect-probe, so older protocol generations are reported on supported POSIX
and Windows hosts without sending them an incompatible frame.

### The discovery key

A daemon is found through its config fingerprint, which names its handshake
and lock files (`stm-daemon-<fingerprint>.json` / `.lock` under `data_dir`).
The fingerprint covers the LTM command line and `ltm_mcp_headers`, so it is an
HMAC under a random key, `<data_dir>/stm-discovery.key` (mode `0600`), rather
than a hash anyone could recompute from a guess. Every STM process that shares
the `data_dir` reads the same key.

The key is created by whatever first needs a daemon to exist — `mms daemon
start`, a hook's spawn request, the standalone proxy when it starts with
`surfacing.use_daemon` on (before it has asked for any daemon), the daemon
itself.
`status` and `stop` only look: they never create the key and never change its
mode. For a key left readable by group or other, the next command that creates
or starts a daemon tries to tighten it to `0600` (on macOS and Linux, and only
if the file can be chmod-ed); these two do not. With no key there is
no fingerprint to look under, so `status` reports `stopped` and `stop` reports
"no running daemon" for this config; on a `data_dir` that holds no daemon
files — or does not exist — they create nothing at all. A daemon can still be
running there: one an earlier build started, or one whose key was removed
while it ran. `status` lists those as daemons under a different config —
through the handshakes they published, or through a held lock when one has
none yet or none any more — and still reports `stopped` for this config, which
has no fingerprint to claim any of them with. Both commands still check
that the directory could be walked; if it could not (a dangling symlink above
it), `status` reports `unknown` (`--json`: an `error` field) and `stop` exits
1. `restart` with no key skips the lock wait and goes straight to `start`.

`status` and `stop` each read the key once, when they start, and use that one
fingerprint for the whole run. A key removed or damaged while one of them is
running does not change which daemon that run reports or stops as this
config's; the next command is the one that sees the change.

A key that exists but cannot be read, or does not hold a key, is an error:

- `start`, `stop`, `status` and `restart` exit 1 with one line naming the file.
  `status --json` reports `"state": "unknown"` with an `error` field, and
  still lists as `foreign` every daemon it finds under `data_dir` — through a
  handshake, or through a lock file with no handshake whose lock is held or
  could not be checked.
- `stop --all` treats every daemon found that way as foreign — this config's own
  included — and acts on them before it reports the key and exits 1: the way
  to stop daemons started under a key that has since been damaged. On macOS
  and Linux it signals them as described above; on Windows it cannot signal by
  pid, so end those processes from Task Manager. One that holds its lock
  without a handshake (starting, or finishing its teardown) is listed and
  waited on like any daemon that is not accepting, never signalled.
- `mms hook` takes its configured `hook.fallback`. Standalone surfacing reads
  the key when it starts and again whenever it asks for a daemon to be
  spawned; from the first of those that fails it logs one warning naming the
  file and reports the daemon as unavailable until STM restarts. A key damaged
  while its daemon keeps answering changes nothing until that daemon is gone.
  `mms health` and `mms doctor` report an unreachable daemon, with their usual
  exit codes, and point to `mms daemon status`.

Moving the file aside lets the next `start` create a new one. A new key means
new fingerprints: daemons still running under the old one are listed as
running under a different config, to be stopped with `stop --all` (on Windows,
from Task Manager), and a standalone
proxy that was already running keeps looking for the old fingerprint until it
restarts — so replace the key only with STM stopped. The key is created with a
hard link (two processes creating it at once must end up with one key), so a
`data_dir` on a filesystem without hard links cannot use the daemon.

Files from a build before the fingerprint was keyed are not cleaned up, and
the lock files keep the old, recomputable fingerprint in their names. After
`mms daemon stop --all`, and with no STM process running under any environment
that uses this `data_dir`, every `stm-daemon-*.json` and `stm-daemon-*.lock`
in it can be deleted; they are recreated on demand. Keep `stm-discovery.key`.

## `mms project` — project-scoped MCP management

`mms project` is a Click subgroup that manages **which MCP servers a given project sees**, separately from the STM proxy gateway config. It writes to a new dotdir, `~/.mms/`, so it doesn't interfere with `~/.memtomem/stm_proxy.json` (the STM proxy bootstrap).

The group ships six subcommands. State lives in three TOML files, a
drift-detection sidecar with its key file and a lock file, plus the explicit
route target:

| Path | Purpose | Commit? |
|------|---------|---------|
| `~/.mms/registry.toml` | Global MCP definition catalog (filled by `mms import --apply`; not by `mms add`) | **No** — gitignore |
| `~/.mms/projects.toml` | Auto-managed projects index (path + last_seen) | **No** — gitignore |
| `<project>/.mms/project.toml` | Per-project enabled MCP names | **Yes** |
| `~/.mms/import_state.toml` | Drift-detection sidecar: the per-server baseline `mms import` records and `mms host` compares against; one per machine, with its own schema version | **No** — gitignore |
| `~/.mms/import_state.toml.key` | Random key the sidecar's drift hashes are computed under (mode `0600`); created by the first `mms import --apply` or `mms host sync --apply` that writes. Not a credential for anything else, but keep it out of bug reports along with the sidecar | **No** — gitignore |
| `~/.mms/.lock` | Advisory cross-process lock taken while the registry or the sidecar is written | **No** |

```
Usage: mms project [OPTIONS] COMMAND [ARGS]...

  Project-scoped MCP management.

Commands:
  init     Create <path>/.mms/project.toml (default path = cwd) and add to index.
  show     Show the detected (or named) project, with init hints when no marker.
  list     List known projects from the index. Mark current cwd's project with `*`.
  enable   Add MCP names to the project's enabled list.
  disable  Remove MCP names from the project's enabled list.
  route    Preview or apply selected registry entries as STM proxy upstreams.
```

### `mms project init`

```
Usage: mms project init [OPTIONS] [PATH]

Options:
  --name TEXT   Override project name (default: dir basename).
  --force       Overwrite an existing .mms/project.toml.
```

Creates `<PATH>/.mms/project.toml` (default: cwd) and appends the project to `~/.mms/projects.toml`. Aborts if the marker exists, unless `--force` is passed.

### `mms project show`

```
Usage: mms project show [OPTIONS] [NAME]

Options:
  --json   Machine-readable output.
```

Without `NAME`: runs the §6 detection algorithm against cwd (marker walk-up → git walk-up → cwd fallback). With `NAME`: looks up the project in the index and shows its marker. When no marker is detected, prints an init hint pointing at `mms project init`.

### `mms project list`

```
Usage: mms project list [OPTIONS]

Options:
  --prune  Remove entries with missing markers or non-directory roots.
  --json   Machine-readable output.
```

Prints all known projects with the current cwd's project marked `*`. `--prune`
removes index entries whose root or `.mms/project.toml` marker is confirmed
missing, or whose root is no longer a directory, and reports each removed entry
by name; it never deletes project files.
If an entry is inaccessible or its marker is invalid or not a regular file,
pruning exits with an error and leaves the entire index unchanged. In `--json`
mode this is a JSON failure document; successful output lists removed entries
under `pruned`.

For a missing marker in an existing directory, named lookup offers two choices:
recreate it with `mms project init <path> --name <indexed name>`, or remove the
stale registration with `mms project list --prune`. The displayed init command
quotes the actual path and name for the native shell (POSIX shell or Windows
cmd.exe). Re-init preserves the registered name but starts with an empty enabled
MCP list; it does not recover deleted selections. Invalid or unreadable markers
must be repaired instead of pruned.

### `mms project enable` / `mms project disable`

```
Usage: mms project enable [OPTIONS] MCPS...
Usage: mms project disable [OPTIONS] MCPS...

Options:
  --project TEXT  Target project (default: detect from cwd).
```

`enable` adds MCP names to the project's `[mcp].enabled` list; `disable` removes them. Both require either a marker at cwd (or up the tree) or an explicit `--project NAME`. `enable` additionally requires a non-empty `~/.mms/registry.toml` — populate it with `mms import --apply` first (plain `mms import` only previews). `disable` works regardless of registry state since it only mutates project state.

`enable` validates every requested name against the registry and rejects unknown ones, listing the registered set as a hint — register or import the MCP first, then enable it. (The validity check was originally deferred to sync time, but no sync surface ever consumed the project enabled list, so a typo would have sat in `project.toml` and silently resolved to nothing at proxy time.) `disable` stays registry-agnostic by design.

Both commands read and validate the projects index before writing the marker. An unreadable or invalid index fails without changing project settings. If the marker is saved but the subsequent index write fails, the command exits 1 and reports the partial completion; it does not roll back the marker. Fix the index write problem and rerun the same command to refresh the index. Repeating an already applied enable/disable is safe and still refreshes the index. The two files are not a single atomic transaction.

### `mms project route`

```
Usage: mms project route [OPTIONS]

Options:
  --project TEXT  Target project (default: detect from cwd).
  --config PATH   STM proxy config target.  [default:
                  (~/.memtomem/stm_proxy.json)]
  --apply         Write the validated additive plan (preview by default).
  --json          Machine-readable output.
```

Routes enabled stdio registry definitions into the proxy. Preview and JSON
output never include entry contents, so registry `env` secrets stay out of
terminal output. Apply holds the proxy config write lock, creates a
backup of an existing config, validates the complete result, and records the
registry origin. Existing equivalent routes are unchanged; name and prefix
conflicts are reported and never overwritten. The command does not prune proxy
upstreams that are no longer selected.

With `--json`, stdout carries one document: `{"action": "route", "ok": true, "mode":
"preview" | "apply", "project", "config_path", "planned", "unchanged", "skipped",
"applied", "backup"?}` on success, and `{"action": "route", "ok": false, "error":
<code>, "message": ...}` with exit 1 on an operational failure, where `<code>` is
`project_not_initialized` (no marker in the current directory), `project_not_found`,
`project_ambiguous`, `project_missing` (indexed, but its root or marker is gone),
`result_invalid` (the routed file would fail validation; nothing is written; carries
`path`), the config-file codes `config_unreadable` / `config_invalid` /
`config_lock_timeout` / `config_lock_unavailable` / `config_write_failed` (the backup
or the write failed, or the config holds a
[number STM cannot write](#numbers-stm-cannot-write), and the file is as it was; carries
`path`) / `config_env_rejected`
(`--apply` under a rejected bare `MEMTOMEM_STM_PROXY` block; nothing is written), or an `mms_*`
state code for a corrupt `~/.mms` file, a `~/.mms` lock that cannot be opened
(`mms_lock_unavailable`), or a `~/.mms` state file that cannot be written
(`mms_state_write_failed`).

## `mms import` — populate the registry from host configs

`mms import` reads MCP definitions out of your existing host configs (Claude Code, Cursor, Codex CLI, Claude Desktop) and previews what it would register; with `--apply` it adds the new ones to `~/.mms/registry.toml`, keeping existing definitions. `mms add` writes to `~/.memtomem/stm_proxy.json` (the STM proxy bootstrap) instead — the mms registry and the STM proxy config are separate files. `mms host sync --apply` (below) also mutates the registry, reconciling it against host config drift.

```
Usage: mms import [OPTIONS]

Options:
  --from [claude-code|cursor|codex|claude-desktop|all]
                          Host config to scan.  [default: all]
  --plan / --apply        --plan (default) prints what would be imported with
                          secrets REDACTED. --apply writes ~/.mms/registry.toml.
  --show-imported         In --plan mode, reveal secret values instead of redacting.
  --allow-project-configs
                          Acknowledge and register MCP entries discovered in
                          project-local config files (.mcp.json /
                          .cursor/mcp.json) under the current directory.
                          Without this flag, --apply refuses to register them.
```

`--apply` refuses to register new entries discovered in `<cwd>/.mcp.json`, `<cwd>/.cursor/mcp.json` or a trusted project's `<cwd>/.codex/config.toml` unless `--allow-project-configs` is passed. One such entry refuses the whole apply, before the registry, import-state sidecar or drift key is written. A repository checkout can ship those files, so adopting them without acknowledgement would let a checkout register a command that later runs with your privileges. Entries from Claude Code's global config (including the `Claude Code (project)` label) are unaffected, since that file is your own config, not the checkout's. The gate only enforces on `--apply`; `--plan` prints a footer warning that `--apply` will require the flag when it finds a new project-local entry and the flag was not passed.

Where each host config lives:

| Host | Path(s) |
|------|---------|
| `claude-code` | Claude Code's [global config](#which-claude-code-config-stm-reads) (user + the project entry Claude Code uses for cwd, `projects.<repository root>.mcpServers`) and `<cwd>/.mcp.json` |
| `cursor` | `~/.cursor/mcp.json` (user) and `<cwd>/.cursor/mcp.json` (project) |
| `codex` | `$CODEX_HOME/config.toml` plus trusted `<cwd>/.codex/config.toml` (an empty `CODEX_HOME` means `~/.codex`; one that is relative or has a `.` or `..` component skips both: `mms import` names them on stderr, and `mms host status`/`sync` report their entries as `not_inspected`) |
| `claude-desktop` | macOS `~/Library/Application Support/Claude/...`; Windows `%APPDATA%\Claude\...`; Linux `~/.config/Claude/...` |

Missing configs are silently treated as "no candidates" so `--from all` works across native Windows, macOS, Linux, and WSL2. A source STM skips for one of the reasons below is different — it may hold servers STM did not see — so `mms import` prints one `Note: <source> not inspected: <reason>.` line on stderr for each such source, ahead of any skipped-entry notes and the result, and when nothing was found it says `No MCP definitions found from --from=<host>; 1 source was not inspected.` (or `<n> sources were`) rather than asking whether the host config is in place. The reasons are the Claude Code ones listed under [Which Claude Code config STM reads](#which-claude-code-config-stm-reads) (a legacy `.config.json` counts there when it exists and also when STM cannot check whether it does, for example after a permission error), the `CODEX_HOME` case in the `codex` row above, a `.mcp.json` that exists but is not a readable JSON object, a Claude Code global config or `.mcp.json` whose `mcpServers` is of another type (JSON `null` included; that one source only — for `Claude Code (project)`, also a `projects` or project entry that is not an object), and a Cursor, Claude Desktop or Codex config that exists but cannot be read. Such a Cursor, Claude Desktop or Codex config counts as unreadable when it is not a regular file, does not parse, is not an object, or holds an `mcpServers` / `mcp_servers` of another type (JSON `null` included); for the Codex user config, also when its `projects`, its entry for the current directory, or that entry's `trust_level` (other than `trusted`, `untrusted` or absent) cannot be read. An unreadable Codex user config skips the project config too, since it is what trusts it. An untrusted `<cwd>/.codex/config.toml` is not read and gets no note.

Entries for STM and for its LTM server are not added: STM would run behind itself, and STM reaches LTM on its own. They are recognized by name only: the command's file name or a whole argument is `mms`, `memtomem-stm`, `memtomem-stm-proxy`, `memtomem` or `memtomem-server`, with or without `.exe`, in any letter case; or the command is a Python interpreter, such as `python`, `python3`, `python3.12` or `pythonw` (`.exe` too), and its `-m` names one of their server modules. `mms import` does not take out one that is already in the registry.

### Secret classification

The env block of each entry runs through a three-signal classifier; the first signal that matches names the reason:

1. **Key pattern** (case-insensitive substring): `*TOKEN*`, `*KEY*`, `*SECRET*`, `*PASSWORD*`, `*PASS*`, `*AUTH*`, `*CREDENTIAL*`, `*API_KEY*`, `*COOKIE*`, `*BEARER*`, `*DSN*`. Hits even if the value is short (`API_KEY=test` is still classified — pattern beats value).
2. **Value pattern**: the whole value parses as a URL with a password (`DATABASE_URL=postgresql://user:pw@host/db` → `URI with password`), or it carries a credential the proxy's privacy scanner recognizes — a JWT, a provider token (`ghp_…`, `sk-…`, also behind a `Bearer ` prefix), a PEM private-key header, or a `password=` / `api_key=` label (→ `credential format`). A URL with a user and no password (`git+ssh://git@github.com/…`, a Sentry DSN — the `*DSN*` key pattern covers that one) is not a password. A URL inside a longer value (`--db=postgresql://user:pw@host`) is not parsed as a URL. The label rule is conservative: `--password=false` is classified as a secret.
3. **Value heuristic**: length ≥ 32 AND the value is mostly base64- or hex-charset (catches opaque tokens stored under unusual key names).

`--plan` prints `<REDACTED>` for any value matching any of the three signals, with the classification reason next to it (e.g. `GITHUB_TOKEN=<REDACTED> ← secret (matches *TOKEN*)`). `--show-imported` reveals the actual values for the user who wants to verify before `--apply`.

### Conflict resolution

When the same name shows up in two places (two hosts in `--from all`, or already in the registry):

* If the entry is **identical** (same `command`, `args`, `env`), it's an idempotent no-op and `--apply` reports `Already up to date.`
* If the entry **differs**, **first-import-wins** — the existing registry entry is kept, the new one is reported as a conflict and skipped. The scanner order for `--from all` is `claude-code → cursor → codex → claude-desktop`.

`mms import` itself has no refresh-on-rerun flag; for an acknowledged restamp of a changed entry, use `mms host sync --apply --force` (below).

### Dangerous env keys

A small set of env keys that could enable code injection through the proxied subprocess (`LD_PRELOAD`, `DYLD_INSERT_LIBRARIES`, `PYTHONPATH`, `NODE_OPTIONS`, etc.) are filtered from every imported entry — they never reach `~/.mms/registry.toml` regardless of which host they came from.

## `mms host` — host-config drift inspection and sync

`mms host` compares the global `~/.mms/registry.toml` catalog and its sidecar
baseline (`~/.mms/import_state.toml`) against MCP entries currently present in host configs.

```
Usage: mms host [OPTIONS] COMMAND [ARGS]...

Commands:
  scan    List MCP entries discovered across host configs.
  status  Show drift state of every registry entry vs sidecar baseline.
  sync    Reconcile registry + sidecar with the union of host scans.
```

`scan` is host-anchored and read-only; it can be limited with
`--from claude-code|cursor|codex|claude-desktop|all` and supports `--json`.
`status` is registry-anchored and read-only, and exits `0` whatever it finds;
drift is an observation rather than a CI failure signal. (A `~/.mms` state
file it cannot read is exit `1`.) `sync` is the ongoing
reconciliation path: `--plan` previews, `--apply` writes, `--apply --force`
adopts entries marked changed (under `--plan`, `--force` only previews that),
and `--yes` bypasses confirmation prompts for scripts. The text preview shows
the `mms host sync --apply` command to run when that run has changes to make,
and says ``Nothing for `<command>` to do.`` when it has none: no entry to add,
remove, backfill or re-stamp, no sidecar row to re-key or clean up. Entries
that command skips, such as a changed entry without `--force` or one that
moved to another host, do not count as changes.

`sync` leaves out the same STM and LTM entries as `mms import` when it adds new
ones. One with an `.exe` launcher name that is already registered is compared with
its host like any other.

`sync --apply` shares the same project-local config gate as `mms import`: new
(ADD-bucket) entries, and — only under `--force` — RESTAMP-bucket entries,
discovered in project-local config files under the current directory are
refused unless `--allow-project-configs` is passed. REMOVE and sidecar
BACKFILL are not gated, since neither adopts a new registry command.

The baseline is a drift hash of each entry's `command`, `args` and `env`,
values included. Because `env` values are often credentials, the hash is an
HMAC under a random per-installation key (`~/.mms/import_state.toml.key`):
`baseline_hash` and `current_hash` in `--json` output are
`hmac-sha256:<16 hex>`, differ from one installation to the next, and cannot
be recomputed from a host config, so a pasted report does not let a reader
check a guessed value. Compare entries by `state`, not by these fields: while
no key file exists `current_hash` is `null`, and so is the `baseline_hash` of
a row written by a release that stored unkeyed hashes.

A sidecar written by a release that stored unkeyed hashes keeps working: its
rows are compared as before, so every entry keeps its state across the
upgrade. `sync --apply` re-keys those rows in place — the `REKEY` line in the
plan, `summary.rekeyed` in `--json` — without re-stamping them, so an entry
that was `changed` stays `changed`; an `mms import --apply` that finds at
least one host definition does the same. If the key file is lost or replaced,
the rows it stamped read `no_baseline` (a comparison under another key would
call every one of them `changed`), and `sync --apply` stamps them again from
the host's current config. A key file that exists but cannot be read, or does
not hold a key, is an error naming the file; it is never overwritten.

A source the scan could not inspect is not read as empty. When STM cannot tell
which [Claude Code config](#which-claude-code-config-stm-reads) or project
entry is in use, or that file or `<cwd>/.mcp.json` exists but is not a readable
JSON object, or when `CODEX_HOME` cannot be placed, or when a Cursor, Claude
Desktop or Codex config exists but
[cannot be read](#mms-import--populate-the-registry-from-host-configs), a registry
entry whose baseline came from that source is `not_inspected`. That holds even when another
host has an entry with the same name, or the baseline cannot be compared (an
unknown hash version, or a drift-hash key that was lost): the entry is not
compared with the other host, and `sync --apply`, with or without `--force`,
neither removes it nor re-stamps its baseline. `status` shows the state with a footer naming the
reason (`--json`: the row's `reason`, and a `not_inspected` count in
`summary`); `scan --json` lists the skipped sources as `not_inspected:
[{"source", "reason"}]`; `sync --json` carries the rows in `plan.not_inspected`
and their count in `summary.not_inspected`. For a skipped source, `reason` is one of `custom_oauth`,
`config_dir`, `home`, `legacy_config`, `unreadable`, `codex_home`, `no_key`,
`mcp_json_unreadable`, `host_config_unreadable`. A missing config, and a readable
one without the entry, are inspected, and the usual matching and baseline rules
apply: the entry can still be `removed_at_host`. One entry of the wrong type inside
a readable server table counts as absent. In Claude Code's global config and
`.mcp.json`, an `mcpServers` of another type (JSON `null` included) makes that one
source `unreadable` or `mcp_json_unreadable`, and so does a `projects`, or an entry
for the current project, that is not an object for `Claude Code (project)` when STM
can name that entry (otherwise the reason stays `no_key`).

A host entry whose name, `command`, `args` or `env` holds a value that is not
valid UTF-8 (a lone surrogate such as the JSON escape `\ud800`) cannot be
hashed or stored. When they scan host configs (`status` does not when the
registry is empty), `status` and `sync` print `Note: skipping '<name>' from
<source> — <field> is not valid UTF-8 (value withheld).` on stderr, as
[`mms import`](#mms-import--populate-the-registry-from-host-configs) does, and
leave that entry out of every printed bucket. A registry entry the scan matches
to such an entry is `not_inspected` with the entry-level reason
`unencodable_entry` (status and sync rows only; `scan`'s `not_inspected` list
names sources, not entries). When the baseline's own source was skipped, the
row carries that source's reason instead. Either way the entry is kept as it
is, and its baseline is neither re-stamped nor
backfilled from another host; an unkeyed (version 1) baseline is re-keyed from
its stored digest, as for any kept row. An unregistered name whose first
definition in discovery order is such an entry is not added, even when a later
host defines the name cleanly; that later definition is listed as a conflict,
unless both name an `.exe` launcher of STM or LTM.

## MCP Tools (5 default + 2 opt-in + proxied)

These are exposed by the `memtomem-stm` MCP server and become available to your agent once it's connected.

The five model-facing tools are advertised by default:

| Tool | Arguments | Description |
|------|-----------|-------------|
| `stm_proxy_describe_tool` | `name`, `part?`, `offset?`, `limit?`, `generation?` | Read bounded metadata pages; defaults to instructions, use `part="input_schema"` for schema recovery and the STM `prefix__tool` name without a host prefix |
| `stm_proxy_select_chunks` | `key`, `sections[]`, `response_format?` | Retrieve sections from a selective/hybrid TOC response |
| `stm_proxy_read_more` | `key`, `offset?=0`, `limit?`, `response_format?` | Read next chunk from a progressive delivery response |
| `stm_surfacing_feedback` | `surfacing_id`, `rating?`, `memory_id?`, `ratings?` | Rate surfaced memories (`helpful` / `partially_helpful` / `not_relevant` / `already_known`); `ratings=[{memory_id, rating}]` for batched per-memory feedback |
| `stm_compression_feedback` | `server`, `tool`, `missing`, `kind?`, `trace_id?` | Report missing info from a compressed response (learning signal); `server`/`tool` must name a tool this proxy serves, by its upstream names |

Eight observability/admin actions are reached through one tool,
`stm_admin(action, params?)`, which is advertised only when
`MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true` is set before server start.
Pass the action's arguments as `params`, e.g.
`stm_admin(action="surfacing_stats", params={"tool": "mem_search", "limit": 5})`.
`stm_admin(action="help")` lists the actions and their parameters, and
`params={"action": "<name>"}` with `action="help"` returns one action's full
documentation. When the dispatcher refuses the arguments, the result is a tool
error with `isError` set; an action's own messages, such as a bad `since`
timestamp, are still returned as text. A string sent for a text parameter is
used as it is, so `"tool": "null"` names a tool called `null`; leave the
parameter out, or send JSON `null`, for no filter. An unknown
action, an unknown key inside `params`, and an unknown top-level key such as a
misspelled `param` are all refused rather than ignored. A value of the wrong
type inside `params` is refused with the parameter name and error type, never
the value.

| Action | `params` | Description |
|--------|----------|-------------|
| `proxy_stats` | — | Token savings, compression stats, cache hit/miss ratio |
| `proxy_cache_clear` | `server?`, `tool?` | Clear response cache (all, by server, by tool, or by server+tool) |
| `proxy_health` | — | Upstream server connectivity and circuit breaker status |
| `surfacing_stats` | `tool?`, `since?`, `limit=10` | Top-line health verdict, surfacing event counts, feedback breakdown, helpfulness %, plus per-tool skip reasons / outcomes / cache hit ratio |
| `selection_stats` | — | Tool-selection telemetry: live write-path counters plus persisted selections by ranker version, server/tool, execution outcomes, and reject reasons |
| `compression_stats` | `tool?` | Compression feedback counts by kind and tool |
| `progressive_stats` | `tool?` | Progressive-delivery follow-up rate, coverage, and per-tool breakdown |
| `tuning_recommendations` | `since_hours?`, `tool?` | Per-tool compression tuning recommendations from the auto-tuner over the last `since_hours` hours (greater than 0, default 24; `"inf"` for all retained rows; apply them with [`mms tune --apply`](#tune)) |

The second opt-in tool, `stm_memory_propose`, submits a pending review-first
candidate to a compatible core and is advertised only when
`MEMTOMEM_STM_FORMATION__ENABLED=true` is set before server start; see
[the review-first tool reference](reference/mcp-tools.md#optional-review-first-tool).

Plus all proxied tools named `{prefix}__{original_tool_name}` (e.g. `fs__read_file`, `gh__search_repositories`).

Proxied tool **titles** — the fields MCP tool-pickers (e.g. Claude Code's `/mcp`) render in place of the name, namely the top-level `title` and `annotations.title` — are automatically prefixed with `[{server}]` for attribution: a `filesystem` server's `Read file` tool appears as `[filesystem] Read file`. Both are tagged, because a client that has both displays the top-level one first. This is separate from the `{prefix}__{tool}` name used when calling the tool, and it kicks in only where the upstream tool already provides a title; tools without one are unaffected and fall back to the prefixed name. Tool `icons` are forwarded exactly as the upstream sent them.

A typical agent session uses a mix of proxied tools and STM-specific control tools:

```mermaid
sequenceDiagram
    autonumber
    actor Agent
    participant STM as memtomem-stm

    Agent->>STM: fs__read_file(path="/big/file.md")
    STM-->>Agent: TOC + selection key (selective compression)
    Agent->>STM: stm_proxy_select_chunks(key, sections=["Config","API"])
    STM-->>Agent: only the requested sections
    Note over Agent,STM: agent reads memories injected at top of fs__read_file response
    Agent->>STM: stm_surfacing_feedback(surfacing_id, "helpful")
    STM-->>Agent: ack (auto-tuner notes positive sample)
    Note over Agent,STM: if stm_admin is advertised
    Agent->>STM: stm_admin(action="proxy_stats")
    STM-->>Agent: token savings · cache hit ratio · stage latency p50/p95/p99
```

## Logging

Log level is controlled via environment variable (no CLI flag):

```bash
export MEMTOMEM_STM_LOG_LEVEL=DEBUG   # DEBUG | INFO | WARNING | ERROR | CRITICAL
```

By default the server logs to **stderr**, which the launching MCP client
captures (or drops) — hard to find when you're diagnosing why the proxy did
nothing. Set `MEMTOMEM_STM_LOG_FILE` to also write to a rotating file:

```bash
export MEMTOMEM_STM_LOG_FILE=~/.memtomem/stm.log
```

The file is created `0o600` (parent dir `0o700`) and rotates at 2 MiB with 3
backups. It's opt-in and additive — stderr logging is unchanged. `mms health`
prints where a newly started server would log (the configured, probed
destination — it runs in a separate process and can't see a live server's
handler): `Logging: stderr only …`, or `Logging: stderr + file <path> …` when
the path is writable, or a `stderr only — configured log file <path> is not
writable` warning when it isn't. If the file can't be opened at startup
(read-only path), the server logs a warning to stderr and keeps running.

Below `WARNING`, those handlers pass only STM's own records (loggers under
`memtomem_stm`). INFO and DEBUG lines from the MCP SDK and the HTTP clients
under it (`mcp.*`, `httpx2`, `httpcore2`, `urllib3`, …) are dropped, because
they carry text STM never rendered: the upstream URL with its query string on
every request, the MCP session id, response headers and reason phrases,
exception text, and whole MCP messages in both directions (#1086). To debug a
transport with them, opt in for that run:

```bash
export MEMTOMEM_STM_LOG_LEVEL=DEBUG
export MEMTOMEM_STM_LOG_DEPENDENCIES=true   # dependency INFO/DEBUG lines too
```

The setting is read at startup, so restart a running daemon for it to apply.
Records at `WARNING` and above pass from every logger either way.

A traceback in those logs keeps its frames (file, line, function, source line)
and each exception's class, but not its message: the last line of each
exception reads `ValueError: [message withheld]`, or
`httpx2.HTTPStatusError: [message withheld; HTTP 500]` when a status code, a
reserved JSON-RPC code or a SQLite result code is known. An upstream, the LTM
server or an LLM provider writes those messages, and can quote a URL query, a
tool argument or part of a header back in them (#1086). Local detail goes too —
an `OSError`'s path, a `KeyError`'s key, notes, a `SyntaxError`'s source text —
and the column carets are not drawn. To see the full text while debugging:

```bash
export MEMTOMEM_STM_LOG_EXCEPTION_TEXT=true   # server and daemon logs
```

`mms hook` and the stderr line printed when the configuration itself fails to
load always withhold.

Every handler STM installs (stderr, the file, the daemon's log, `mms hook`'s
stderr) escapes the message of each record it writes, and an attached
traceback: a bidi control, an escape sequence or another control character
renders as `\uXXXX`. A message is escaped whole, line breaks and tabs
included, so it is always one line: an upstream key or `prefix` with a
newline in it — config does not restrict their characters — stays on the line
that names it instead of starting what looks like a record of its own
(#1425). A traceback is escaped line by line, so a hostile upstream key in a
`MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<KEY>__…` variable cannot reorder the
lines around a validation traceback or drive the terminal (#1173). A newline
in such a key still splits the traceback's location line in two; the escaping
keeps line structure, so that second line is not marked as injected.

See [Configuration → General](configuration.md#general) for details.

## Trimming the advertised MCP tool surface

STM advertises five model-facing MCP tools by default (full tool metadata,
progressive-delivery unlocks and feedback channels). Eight operator-facing
observability / admin actions are served by one more tool, `stm_admin`, which is
off by default. On clients that eager-load MCP tool schemas into the model
context at session start, every advertised tool costs schema tokens on each
request, so the eight actions share one schema instead of carrying eight.

Set the following and restart STM to advertise `stm_admin` over MCP:

```bash
export MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true
```

- **Claude Code**: no effect needed — Claude Code lazy-loads MCP
  tool schemas via `ToolSearch`, so advertised count is
  near-free.
- **OpenAI Codex CLI** and other eager-loading clients: turning it on
  costs one tool schema. To keep it off regardless of the environment,
  use the downstream per-server filter if your client supports one. For Codex:

  ```toml
  # ~/.codex/config.toml
  [mcp_servers.memtomem-stm]
  disabled_tools = ["stm_admin"]
  ```

The STM-side flag and the downstream filter are equivalent at the wire level.
