# Toolgraph Policy Gateway

This guide connects Toolgraph's policy compiler to STM's runtime MCP gateway.
The two packages stay independent: Toolgraph writes one portable JSON artifact;
STM validates and enforces it without importing Toolgraph or opening its graph
database on the call path. This boundary is an instance of the integration
contract pattern recorded in
[ADR 0001](../adr/0001-ecosystem-integration-contracts.md).

Start in `review`. Rejected tools remain visible and callable while STM records
what strict mode would block. Move to `strict` only after `status` and `explain`
match the intended catalog.

## Prerequisites

- STM installed (see [Getting Started](../getting-started.md#1-install)). You
  do not need an existing STM configuration: if there is none, `mms add` in
  step 1 creates the config file. If you already have one, `mms doctor`
  should report no FAILs before you start.
- A Toolgraph graph that crawled those same upstream MCP servers.
- The same agent id and qualified `server::tool` names on both sides.

For a Docker-free producer example, complete Toolgraph's
[beginner guide](https://github.com/memtomem/toolgraph/blob/main/docs/beginner-guide.md).
It creates the `vibe-coder` agent, crawls the bundled `policy-gateway` server,
and authors one eligible and one rejected decision.

## 1. Keep server identities aligned

The simplest setup uses the same name in both configurations. For `--command`,
use the decoded `command` value of the `policy-gateway` entry in the
quickstart's `servers.yaml`, which is the Python that Toolgraph runs on. Its
script path is relative to `toolgraph-quickstart`, so give STM the absolute
path. Keep both layers of quotes around it, because `mms add` splits `--args`
again:

```bash
mms add policy-gateway \
  --command "/absolute/path/to/python" \
  --args '"/absolute/path/to/toolgraph-quickstart/policy_gateway_server.py"' \
  --prefix policy \
  --compression none \
  --validate
```

Every upstream needs its own prefix, and `mms add` refuses one that is already
in use. This guide uses `policy` rather than `demo`, which `mms init --demo`
gives its demo upstream. If you choose another prefix, use it in place of
`policy` in the tool names below.

`mms add` saves the upstream; it does not register STM with an MCP client.
If STM is not registered with your client yet, `mms doctor` warns that no host
registration was detected. Register it now, as in
[Register STM with a client](../getting-started.md#3-register-stm-with-a-client),
for example with `mms register --client auto`, so the restarts below start
STM with this config.

Toolgraph must crawl that upstream as `policy-gateway`; its qualified key is
therefore `policy-gateway::read_note`. STM's public client-facing alias remains
`policy__read_note`. If an existing STM connection key differs from the crawled
name, set `toolgraph.server_name_map` explicitly before applying policy.

## 2. Publish a review bundle first

Run this from `toolgraph-quickstart`, because Toolgraph reads
`.toolgraph/config.json` from the working directory by default. If you
initialized the graph in a source checkout instead, compile with `uv run
toolgraph policy compile` from that checkout, here and in section 4, and
register the fixture your crawl used.

```bash
toolgraph policy compile \
  --agent vibe-coder \
  --profile review \
  --output ~/.memtomem/toolgraph/policy-bundle.json
```

STM enforces a bundle only for the agent it is configured as. That is
`toolgraph.agent_id`, which defaults to `stm-proxy`, and `mms gateway mode`
leaves it as it is. Set it to the bundle's agent in the config file `mms add`
wrote in step 1 (`~/.memtomem/stm_proxy.json` by default). A config fresh from
`mms add` has no `toolgraph` object, so add the top-level `toolgraph` member
shown here next to the file's other members; if the file already has one, add
the key to it:

```json
{
  "toolgraph": {"agent_id": "vibe-coder"}
}
```

Without it, `status` reports the bundle invalid: `bundle agent 'vibe-coder'
does not match 'stm-proxy'`.

Then apply the matching STM profile:

```bash
mms gateway mode review \
  --bundle ~/.memtomem/toolgraph/policy-bundle.json \
  --apply
mms gateway status
mms gateway explain policy-gateway::read_note
mms gateway explain policy-gateway::publish_note
```

When the configuration loads the way the server reads it and Toolgraph is
enabled in bundle mode, `status --json` reports `valid`; with
`valid: true` it also reports the exact bundle digest, graph identity and
generation, and eligible/rejected counts. `valid` is absent when Toolgraph is
disabled or its source is not `bundle`, which an environment override can cause
even after `mode --apply`. Automation should require `valid: true` before
reading those fields; status commands remain informational and can return a
JSON diagnostic for an invalid artifact. `explain` reads the bundle only and never calls the upstream.

Both read the configuration the way the server starts, so `MEMTOMEM_STM_*`
values exported in your shell apply over the file; `env_overrides` names the
gateway fields they set. Variables set only in an MCP client registration's
`env` block are not in your shell: run the command with them set to see the
configuration and bundle decisions that registration starts with. Neither
command sees a running server's live catalog. See the
[gateway CLI reference](../reference/cli-gateway.md#toolgraph-policy-gateway)
for the fields and the cases that still differ from startup.

Restart the MCP client after applying the bundle. STM registers its advertised
tool list when the MCP server starts, so the client should reconnect before
you judge which tools are visible.

## 3. Verify review behavior

In the Toolgraph fixture, both `policy__read_note` and `policy__publish_note` remain
visible under review. Calls are allowed, while `stm_admin(action="proxy_health")`
reports the review would-block count when the MCP client registration sets
`MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true`. Restart the client after
adding that environment value, then call `stm_admin(action="proxy_health")` from the client.
The underlying gateway status field is `would_block_calls`.

The counter records policy decisions, not raw arguments or results.

## 4. Move to strict

Compile the strict artifact to a new path, then switch STM to it. Compiling
over the review bundle would leave a strict bundle under the active `review`
profile until the mode changes, and `status` reports that as a profile
mismatch. `mode --apply` writes the profile and the bundle path in one config
write. Compile from the same directory as in section 2:

```bash
toolgraph policy compile \
  --agent vibe-coder \
  --profile strict \
  --output ~/.memtomem/toolgraph/policy-bundle.strict.json
```

Switch only after the compile succeeded: `mode --apply` saves the config
before it looks for a usable file at the bundle path, and it does not
validate the bundle's contents; `mms gateway status` below does. A strict
mode pointing at a missing file withholds the proxied tools and fails
startup.

```bash
mms gateway mode strict \
  --bundle ~/.memtomem/toolgraph/policy-bundle.strict.json \
  --apply
mms gateway status
```

Before restarting, check that `status` prints `active:` with profile `strict`
and the new bundle path, not `INVALID:`.

From here on, compile strict updates to
`~/.memtomem/toolgraph/policy-bundle.strict.json`: it is now the bundle STM
reads, and the review path is no longer active.

Restart the MCP client again. Rejected, missing, unmapped, or contract-drifted
tools are no longer advertised, and direct calls through an already registered
handler are blocked before telemetry, response-cache lookup, or upstream
dispatch.

## Give each agent role its own tool set

An STM process enforces one Toolgraph agent, so roles such as a reviewer and
an implementer each get their own bundle, config file and MCP registration.
In Toolgraph, declare each role as an agent and grant it its tools.
`ingest-manifest` replaces the graph's authored governance, so edit the full
manifest rather than loading a fragment. With the quickstart fixture, grant
`read_note` to both roles and `publish_note` to the implementer only, and
remove the DENY binding on the drafts resource, which rejects `publish_note`
for every agent. Ingest the edited manifest, then compile one bundle per role
from the same directory, so Toolgraph reads the same `.toolgraph/config.json`
and graph (for the quickstart, `toolgraph-quickstart`); the reviewer's reports
1 eligible and 1 rejected tool, the implementer's 2 and 0:

```bash
toolgraph policy compile --agent reviewer --profile strict \
  --output ~/.memtomem/toolgraph/reviewer.json
toolgraph policy compile --agent implementer --profile strict \
  --output ~/.memtomem/toolgraph/implementer.json
```

Copy the working STM config once per role, for example to
`~/.memtomem/stm_proxy.reviewer.json`, and make later upstream edits in every
copy. In each copy set `toolgraph.agent_id` to the role and
`toolgraph.bundle_path` to its bundle, then run
`mms gateway mode strict --config <file> --apply`.
`mms gateway status --config <file> --json` should report `valid: true`, the
role as `agent` and `profile: "strict"`, and
`mms gateway explain policy-gateway::publish_note --config <file>` looks up
that role's decision for one tool. Keep one file per role rather than overriding
the agent or bundle with environment variables: `status` and `explain` apply
only the variables in their own environment, so an override set in a
registration's `env` shows up only when you run them with it.

Register STM once per role, in that role's own client configuration. For
example, `mms register --config <file> --client json` in a role's project
directory writes a `.mcp.json` entry that sets
`MEMTOMEM_STM_PROXY__CONFIG_PATH` to the file. It keeps an existing
`memtomem-stm` entry unless you pass `--replace-registration`, and replacing
a stdio entry keeps environment values it does not manage. Check that each entry
points at its role's file, then restart each client and confirm in each role's
session that the proxied tools listed are only that role's (STM's own `stm_*`
tools appear alongside them). With the quickstart grants, the reviewer's call
to `policy__publish_note` is refused and the implementer's succeeds.
`mms gateway status` sees the environment it runs in, not the one the client
starts STM with, so it does not show an override that reaches STM only from
the client's environment. The session checks verify behavior, not which file was loaded: two
bundles with the same decisions pass them alike. To confirm the artifact,
compare the bundle digest `stm_admin(action="proxy_health")` reports in the
session (with the observability tools enabled, as in step 3) against the
digest `mms gateway status --config <file>` prints, which it does only for a
valid bundle (`valid: true` with `--json`).

After the restart, a strict registration advertises only the proxied tools its
role's bundle makes eligible, a call to a name it does not advertise fails as
an unknown tool, and advertised tools still pass the policy check on every
call. Under `strict`, a bundle whose agent or profile does not match makes
startup fail; under `review` or `explore`, STM logs a warning, starts, and
lets the calls through.

STM does not know which agent is calling: the registration is the role. The
separation holds only when each role's session is given only its own
registration, and no direct registration of the same upstream; which session
sees which registration is the host's configuration. STM separates only the
calls that go through its registration. An agent that runs with the
operator's file or shell access can edit its own bundle and config, or start
the upstream itself, so where the split is a security boundary, the host must
also keep each role away from the policy files, the other registration and the
upstream. On POSIX systems STM logs a best-effort warning for some ownership
and permission problems on the bundle's path, but still loads it in `strict`
(#707). The check is incomplete, so no warning is not an assurance.

The roles separate tool sets, not STM's state. Unless the files set their
own paths, both processes use the same response cache, metrics and feedback
stores. One role can be served a response the other role cached when both
files configure that upstream identically, and strict health filtering
counts both roles' upstream errors, so one role's failures can withhold a tool
the other role's bundle grants at its next startup.

## Updating policy safely

1. Crawl the live upstream again when its tool contract changes.
2. Update and ingest the governance manifest.
3. Compile a bundle whose profile matches STM's active profile.
4. Check `mms gateway status` and the relevant `explain` results.
5. Restart STM/the MCP client to refresh the advertised tool list.

An already running STM process checks the bundle before each proxied call, so
a new strict denial blocks immediately and cannot be bypassed by a warm cache.
The external MCP `tools/list` registry is rebuilt only when an upstream
replaces its own catalogue (#917) — a bundle change alone does not rebuild it; its
visibility change appears after restart. A malformed or missing strict bundle
causes startup to fail closed. Review keeps the last known good snapshot and
surfaces degraded status instead.

Under a **stdio** gateway (`toolgraph.source: "stdio"`) the consult runs once,
at startup, and the verdict map is held for the session. The snapshot also
records which candidates it covered, so a tool an upstream adds *after* that
consult was never put to the graph and is treated as unjudged rather than
approved: it takes the `toolgraph_unconsulted` reason, which rides the profile
ladder like any other — `strict` withholds it, `review` demotes it, `explore`
ignores it. Under `strict` this means a genuinely new upstream tool cannot be
advertised until STM restarts, **even when the graph would have granted it**.
Restart STM/the MCP client to pick it up. Bundle mode has no equivalent state:
with a valid bundle loaded, its decisions are rebound against the live
catalogue by the next proxied call or advertisement build after the catalogue
changes. A new tool the bundle has a decision for, with a matching contract,
follows that decision; one it has no decision for becomes `toolgraph_unmapped`,
and one whose contract differs from the decision's becomes `toolgraph_drifted`.

## Trust and troubleshooting

- `bundle_digest` is the SHA-256 of the exact artifact bytes for identity and
  reporting; it is not a signature. Protect the bundle and config with local
  filesystem permissions.
- `toolgraph_drifted` usually means the live description, input schema, or MCP
  annotations changed after Toolgraph crawled the server.
- `toolgraph_unmapped` usually means STM's upstream connection key does not
  match the server name Toolgraph crawled.
- A bundle whose agent or profile does not match the config is rejected, never
  adopted. Under `strict` that fails closed; under `review` or `explore` STM
  warns, reports degraded status, and keeps its last known good snapshot (none
  at startup, so calls go through). A running STM applies the same checks
  again at the next proxied call or advertisement build after the config's
  agent, profile or bundle path changes, even when the bundle file is
  unchanged. Under `strict` a mismatch then denies proxied calls and withholds
  the tools from the next advertisement build; under `review` STM reports
  degraded status, keeps the last valid bundle (rebound to the current
  `server_name_map` and catalogue) and records would-block calls; `explore`
  ignores Toolgraph rejections.
- STM bundle mode never launches Toolgraph. Toolgraph and Ladybug may be fully
  stopped after the bundle is published.
