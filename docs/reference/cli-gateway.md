# Gateway CLI Reference

All three installed scripts resolve to the same Click command group:
`mms`, `memtomem-stm`, and `memtomem-stm-proxy`.

```text
Usage: mms [OPTIONS] [COMMAND] [ARGS]...
```

A bare invocation on a TTY prints help. With piped stdin it starts the MCP
server, which lets any entrypoint be registered with an MCP client.

## Setup and registration

| Command | Purpose |
|---|---|
| `mms try` | Try selective compression on a bundled issue thread offline and see a bundled example memory added to a response; the output names the settings the trial ran under and the defaults for a server you add |
| `mms init` | Guided first-time setup, optional probe, and client registration |
| `mms register` | Register an existing STM configuration with a client |
| `mms add` | Add one upstream; supports stdio, SSE, and Streamable HTTP |
| `mms add --import` | Select existing host definitions through the guided importer |
| `mms list` | List configured upstreams without probing them |
| `mms remove NAME` | Remove an upstream from STM only |
| `mms prune` | Remove matching direct host registrations after backup |
| `mms eject` | Restore an imported host entry and remove it from STM |

Not every command accepts `--config`; use the command's own `--help` output as
the option source of truth. Where the flag exists but is not typed, the CLI
resolves `MEMTOMEM_STM_PROXY__CONFIG_PATH` before the default path, matching
the proxy server (explicit `--config` > env `CONFIG_PATH` > default).

`mms register` writes the proxy path plus managed shared-daemon, surfacing
timeout, and query-text privacy values into new client registrations. Existing
registrations are keep-by-default; use `--replace-registration` to refresh
those managed values explicitly.

## Diagnostics and control

| Command | Purpose |
|---|---|
| `mms config validate` | Report parse, schema, and unknown-key failures |
| `mms status` | Static path/enabled/server-count summary |
| `mms health` | Staged upstream and LTM connectivity probes |
| `mms doctor` | PASS/WARN/FAIL setup verdict with next actions |
| `mms surfacing NAME [on|off]` | Inspect or persist an upstream surfacing toggle |
| `mms stats` | Read durable compression/surfacing statistics |
| `mms tune` | Preview or apply per-tool compression recommendations |
| `mms selection replay` | Evaluate selection telemetry and the labelled corpus without applying config |
| `mms selection feedback` | Attach a user-correction or operator-override label to one recorded tool selection |
| `mms version` | Print the installed version |

## Toolgraph policy gateway

Use the portable bundle path when Toolgraph should remain a control plane and
STM should be the runtime enforcement gateway:

```bash
mms gateway mode review --apply
mms gateway status
mms gateway explain server::tool
```

`mode` is preview-only unless `--apply` is present. It aligns
`exposure.profile` and `toolgraph.query_profile`, enables `source: "bundle"`,
and leaves bundle publication to `toolgraph policy compile`. The preview
summarizes the proposed mode and bundle settings, with the agent from the file,
and warns on stderr when `MEMTOMEM_STM_*` values in its environment set a field
`mode` shows or writes (the two profile fields or `toolgraph.enabled`, `source`,
`bundle_path`, `agent_id`), since those values take precedence over the file.
It does not validate those values, the configuration or the bundle.
`status --json` reports the policy source and switches. Only with
`toolgraph.enabled` true and `toolgraph.source` `bundle` does it also check the
bundle, even with the proxy disabled: `valid` is false, with an `error`, when
the two profile fields differ (this error takes precedence over a path error,
and the bundle's contents are not read), when the bundle path cannot be
resolved or read, or when the bundle does not load for the configured agent and
profile. A valid bundle is identified by `bundle_digest`, `graph_instance_id`
and `graph_generation`, which appear only with `valid: true`; outside enabled
bundle mode the report has no `valid` key. `explain` shows one qualified tool
decision without calling the upstream.

When the bundle path names a regular file, `status` also reports the provenance
advisory the server logs at bundle adoption: signs that a user other than the
one running the check (or root) could substitute the bundle — for example a
symlink on the path that someone else could re-point, a bundle file writable by
group or others, or a directory above it that lets others rename its entries
or that someone else owns. Some findings are conservative: they name a
possibility from mode and ownership bits, not a confirmed exposure. The bundle
is unsigned, so whoever can replace it can change the Toolgraph eligibility
decisions the proxy enforces. It is advisory only: a finding changes neither
`valid` nor whether the server adopts the bundle. `status --json` carries it as
`provenance_warnings`, independent of `valid`: absent outside enabled bundle
mode and when the path does not resolve to a regular file; `null` on Windows, where it is not checked; otherwise a list
of findings, where `[]` means none were reported, not that the bundle is safe.
The check reads POSIX owner and mode bits only, so extended ACLs are not seen.
The text output prints it as a `provenance (this path, now):` line. It is this
command's own look at the path: its effective user, its working directory for a
relative `bundle_path`, its `~user` lookup and the current symlink target and
permissions. It is taken separately from the read behind `bundle_digest`, and a
running server may have adopted a different file. The server's own findings are
in its log: one warning when it adopts a bundle with findings, repeated only
when the reported findings or their order change, or after the bundle state
was retired or the server restarted, and nothing when there are none — so a
quiet log is not a record of a check that came back empty.

After `--apply`, `mode` reads the configuration the way the server starts and
warns when `MEMTOMEM_STM_*` values override a field it wrote (the two profile
fields or `toolgraph.enabled`, `source`, `bundle_path`). It then names no
publish target. When the resulting configuration is `strict` bundle mode, it
warns if it finds no usable file at the bundle path (naming a directory as
one) or if `toolgraph.query_profile` differs from `exposure.profile`, because
a server would refuse to start. Under `review` or `explore` bundle mode it
warns about a profile mismatch too: the bundle is not adopted, so a server
starting with that configuration runs without a Toolgraph bundle policy, and a
running one that reloads into the same mismatch keeps its previous bundle
snapshot only if it has one. With the
proxy disabled, these warnings say the startup consequence applies once it is
enabled. A bundle path whose `~user` cannot be resolved is not named as a
publish target. Under `review` and `explore`, naming the publish target adds
no probe of the bundle path: it is only expanded for display. It does not
validate the bundle's contents; `status` does when
Toolgraph is enabled in bundle mode, the two profile fields match and the
bundle path can be resolved and read.
If the configuration cannot
be read that way, `mode` says that overrides and the bundle were not checked.
The write stands and the exit code is 0 in all of these cases. The answer is
for the selected config file with the command's own environment and working
directory, not an MCP client registration's `env` block.

Bundle changes gate proxied calls immediately; restart STM/the MCP client to
refresh which tools appear in the external MCP `tools/list`. See the
[Toolgraph Policy Gateway guide](../guides/toolgraph-policy-gateway.md) for the
review-first workflow.

`status` and `explain` read the configuration the way the server starts:
`MEMTOMEM_STM_*` values in the command's own environment apply over the file,
and `env_overrides` in `--json` (an `environment overrides:` line otherwise)
names the gateway fields they set, such as `toolgraph.agent_id` or
`exposure.profile`. A runtime configuration the server could not start from is
reported as `config_invalid`. So is a file that fails validation as merged: the
server then starts from the environment and defaults alone, and these commands
report the failure instead of describing that fallback. In
`status --json`, `enabled` is the Toolgraph switch (`toolgraph.enabled`) and
`proxy_enabled` the proxy switch (`enabled`); `explain --json` carries both
(`toolgraph_enabled`, `proxy_enabled`) with `profile`, and its human output says
when either switch is off. The environment is the command's, not an MCP client
registration's: to check what a registration's `env` block does, run the
command with those variables set. To check the file alone, run it without
`MEMTOMEM_STM_*` variables and confirm `env_overrides` is empty. Two more cases
differ from startup: a file whose `upstream_servers` is not an object fails
here even when the environment would replace it, and an empty
`MEMTOMEM_STM_PROXY__CONFIG_PATH` selects the default file here, while the
server tries the working directory, cannot read it as a file, and falls back to
the environment and defaults.

`mms --version` and `mms version` are equivalent. `mms stats --source mcp`
selects proxied calls; `--source hook` selects native-hook metrics.

## Output contracts

Commands offering `--json` emit one JSON document for well-formed invocations,
including operational errors. Click usage errors remain plain stderr with exit
2 and no JSON stdout. Consumers must parse by key because additive fields may
appear without a behavior-change release.

Mutating commands use a configuration write lock and preserve unknown config
keys. Preview/apply commands do not write until `--apply` is supplied.

`mms selection replay --json` is a read-only, stable report surface. Production
logs contribute observational joins and execution diagnostics; counterfactual
ranking uses the packaged sanitized corpus. See
[Offline Tool-Selection Evaluation](../selection-evaluation.md).

For workflows and troubleshooting, see [Getting Started](../getting-started.md)
and [Operations](../guides/operations.md). Run `mms <command> --help` for the
complete live flag list.
