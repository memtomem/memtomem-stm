# Getting Started

This guide takes a new installation from zero to one verified proxied tool.
Long-term-memory (LTM) surfacing is optional: the proxy still compresses and
caches upstream MCP responses when no LTM server is configured. This STM
feature is separate from Claude Code auto memory and Codex local memories; see
[Which memory layer does what?](surfacing.md#which-memory-layer-does-what).

## 1. Install

```bash
pip install memtomem-stm
```

With `uv`, install the global CLI with `uv tool install memtomem-stm` or run it
without installing with `uvx memtomem-stm --help`. The three console scripts
`mms`, `memtomem-stm`, and `memtomem-stm-proxy` are interchangeable. This
guide uses `mms` for operator commands and the explicit `memtomem-stm` server
command in MCP client registrations.

For an existing installation, upgrade and validate it before changing any
client registration. Read the target release's [Upgrade notes](../CHANGELOG.md)
first. When a note says the daemon protocol changes, quit the MCP hosts and run
`mms daemon stop` with the old build before upgrading, following
[Upgrading](guides/operations.md#upgrading); the new build cannot reach a daemon
the old one started.

```bash
uv tool upgrade memtomem-stm                 # uv tool installation
python -m pip install --upgrade memtomem-stm # virtualenv / pip installation
mms version
mms doctor
```

Existing client registrations are preserved unless `--replace-registration` is
explicit.

## Try compression before registering a client

Run `mms try` to read the same bundled issue directly and through STM. It
counts the characters in every returned text block, including the follow-up
that retrieves the final decision, and checks the supporting sentence. Memory
surfacing is off for that count. It then reads the issue once more with
surfacing on, against a bundled stand-in for the LTM server that returns one
fixed memory, and prints the memory STM added to that response. The stand-in
shows where a memory goes, not how one is found: to surface your own, see
[Surfacing](surfacing.md#ltm-connection).
The temporary proxy and its local stores are discarded at exit.

The trial reads the thread under selective compression with a configured budget
of 2,000 characters, and prints those settings before the counts. A server you
add gets `auto` compression with a configured budget of 16,000 characters
unless your config sets another. The bundled thread fits that budget, so
under those defaults STM does not compress it;
[Compression](compression.md) describes the other strategies.

To use your own server, run `mms add --import` from the project you use in
Claude Code or Codex. Choose one server, check its proposed tool prefix and
save the import. Keep the direct registration while trying the proxy. Register
with your chosen client, restart it and paste the prompt printed by the
importer. Run `mms stats --week --source mcp` before and after the lookup and
check that the count increases for your server and tool. To undo an import
whose direct registration you kept, run the displayed `mms remove` command.
If the server is defined only in Codex TOML, follow the
[Codex stdio import and project routing steps](guides/project-scoped-mcps.md),
then register with `mms register --client codex` and verify the count as above.

## 2. Add an upstream

The shortest path uses a bundled read-only server, needs no Node.js or network,
and can register STM with the detected client:

```bash
mms init --demo --client auto
mms doctor
```

After restarting the selected client, ask it to call
`demo__demo_search({"topic": "cache"})`. The demo path exposes
`demo__demo_search` and `demo__demo_issue_thread`; it does not expose
filesystem tools. `mms init --demo` saves the issue-thread tool with the
settings `mms try` reads it under, and [step 5](#5-call-a-proxied-tool) asks
the client for it.

On Windows 11, run the same commands in PowerShell (`py -m pip install
memtomem-stm` is an alternative when `pip` is not on PATH). Native Windows and
WSL2 are separate installations with separate home directories and client
registrations; choose one environment and keep the client, Python, and STM in it.

For a non-interactive filesystem example:

```bash
mms add filesystem \
  --command npx \
  --args "-y @modelcontextprotocol/server-filesystem /home/user/projects" \
  --prefix fs
mms register --client auto
mms doctor
```

PowerShell uses the same arguments on one line; replace the path with a native
Windows absolute path:

```powershell
mms add filesystem --command npx --args "-y @modelcontextprotocol/server-filesystem C:\Users\you\projects" --prefix fs
mms register --client auto
mms doctor
```

The prefix becomes the public tool namespace, such as `fs__read_file`. It must
be unique and short enough to fit the MCP tool-name limit after the client adds
its own server prefix.

## 3. Register STM with a client

`mms register` supports Claude Code, Codex, automatic detection, or a generic
JSON configuration. Registrations use the current Python executable's absolute
path and pass the selected proxy config explicitly, which avoids PATH drift on
Windows and GUI-launched clients. New registrations also pin shared-daemon use,
the effective surfacing timeout, and non-persistent query text in the host
environment. Existing registrations are kept unchanged unless
`--replace-registration` is explicit; a JSON/Codex refresh preserves unrelated
environment values, and JSON refreshes preserve unknown host fields. In a JSON
refresh the exceptions are the fields that reach a remote server, which are
removed, and `env`, which is kept only from a stdio entry that has a command
(see [`register`](cli.md#register)).

```bash
mms register --client claude
mms register --client codex
mms register --client auto
```

For other JSON-based clients:

```json
{
  "mcpServers": {
    "memtomem-stm": {"command": "memtomem-stm"}
  }
}
```

Codex discovery honors `CODEX_HOME` when it is an absolute path with no `.` or
`..` component (an empty one means `~/.codex`). As a project config, the current
directory's `.codex/config.toml` is read only when the user Codex config marks that
directory's resolved path with `trust_level = "trusted"`. `mms import --from codex` previews
what it finds; add `--apply` to write the separate project registry at
`~/.mms/registry.toml`. Applying a new entry from the project file also needs
`--allow-project-configs`. The command does not add an upstream to
`~/.memtomem/stm_proxy.json` and does not ingest Codex's
`$CODEX_HOME/memories` store.

## 4. Verify the setup

```bash
mms doctor
```

Setup is complete when `mms doctor` exits 0 and the client lists at least one
proxied tool. WARNs are allowed. An `ltm server` warning concerns proactive
memory surfacing only — usually that it is unavailable, or, when the row says
doctor reached no daemon, that doctor could not confirm it from its own
settings. It does not disable proxying, compression, or caching, and it does
not change the client's own memory settings.

Use these commands when more detail is needed:

```bash
mms status   # static config summary
mms list     # configured upstreams
mms health   # live upstream and surfacing probes
```

## 5. Call a proxied tool

For the bundled demo, ask the client to use `demo__demo_search`. For the
separately registered filesystem server, ask it to use `fs__read_file`. STM
advertises these wire aliases as `<prefix>__<tool>`; a client may display them
with its own prefix, for example
`mcp__memtomem-stm__fs__read_file`. Calls made through a client's built-in
`Read`, `Bash`, or similar tools do not cross the MCP proxy boundary. The
optional [`mms hook`](guides/native-hooks.md) observes some native PostToolUse
events, but it is not a replacement for the proxy.

With the bundled demo you can also read the issue thread from `mms try` in the
client. In Claude Code or Codex CLI, ask:

```text
Use the demo__demo_issue_thread tool: what was the final decision?
```

STM returns a table of contents in place of the thread. The client is expected
to follow up with `stm_proxy_select_chunks` for the `Final decision` section.
Which sections it asks for is the client's choice, and the tool arguments it
shows say what it chose. A broader question, one that also asks for the
evidence for example, can lead it to ask for more sections, and a request for
all six returns more text than the direct call.

Then run `mms stats --week --source mcp`. With no other `demo_issue_thread`
call in the report's window (today and the six UTC dates before it), one read
and one successful follow-up give this line:

```text
demo / demo_issue_thread: 1 calls, 8,810 initial text chars saved, 0 upstream calls avoided, 0 read_more, 1 select_chunks
```

`8,810` is what compression took out of the first response; a memory STM adds
to that response does not change the number. `1 select_chunks` says one
follow-up succeeded, not which sections it asked for. With earlier calls in the
window, compare the line before and after the request: when both reports
cover the same dates (the first line of each gives them), both lines show
numbers and nothing else called the tool in between, the calls rise by 1, the
saved characters by 8,810 and `select_chunks` by 1.

This step relies on the tool override a fresh `mms init --demo` saves, which
`mms list` shows as `"demo"/"demo_issue_thread": selective (tool override)`.
A config that an earlier version's `mms init --demo` wrote does not have it.

## Next steps

- [Browse the documentation by task](README.md)
- [한국어: Claude Code와 Codex CLI를 위한 시작 가이드](guides/vibe-coding-getting-started-ko.md)
- [Enforce Toolgraph policy bundles through the STM gateway](guides/toolgraph-policy-gateway.md)
- [Operate and troubleshoot STM](guides/operations.md)
- [Bridge supported native-tool events](guides/native-hooks.md)
- [Manage project-scoped MCP definitions](guides/project-scoped-mcps.md)
- [Choose compression behavior](compression.md)
- [Configure proactive memory surfacing](surfacing.md)
- [Resume a project with reviewed memory](guides/reviewed-memory-resume.md)
