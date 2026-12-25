"""``mms project`` Click subgroup — project state and proxy routing.

Six subcommands: ``init / show / list / enable / disable / route``. State
reads/writes go through :mod:`memtomem_stm.mms.state`; project
detection through :mod:`memtomem_stm.mms.detect`.

The W1 contract for ``enable`` against an empty registry is a
*graceful friendly error* (not a crash) — the registry is filled by
``mms import --apply`` (PR2). The literal message is pinned by tests.
"""

from __future__ import annotations

import json as _json
import stat
from pathlib import Path
from typing import Any

import click

from memtomem_stm.cli._defaults import DEFAULT_PROXY_CONFIG, resolve_cli_config_path
from memtomem_stm.cli._display import _disp
from memtomem_stm.cli._mms_errors import CodedFailure, surface_mms_state_errors
from memtomem_stm.utils.json_out import dumps as _json_dumps
from memtomem_stm.cli._write_lock import with_config_write_lock, with_write_lock
from memtomem_stm.mms import state
from memtomem_stm.mms.detect import Project, Source, detect_project

# ---------------------------------------------------------------------------
# Pinned UX strings — kept here as constants so tests assert against the
# *symbol* and any rewording is a single-place edit.
# ---------------------------------------------------------------------------

_REGISTRY_EMPTY_MSG = (
    "Registry is empty.\n"
    "  Run `mms import --apply` to import existing MCP definitions\n"
    "  from host configs, then re-run this command.\n"
)


def _show_no_marker_no_git_text(cwd: Path) -> str:
    # A path is as unvalidated as argv: on POSIX a byte that is not valid UTF-8
    # decodes with ``surrogateescape``, so a directory name alone is enough to
    # put a lone surrogate here — no hostile config required (#780).
    return (
        f"No project marker (.mms/project.toml) or git repo found at {_disp(str(cwd))}.\n"
        f"Cwd-fallback project: '{_disp(cwd.name)}' (anonymous, not registered).\n"
        f"  Run `mms project init` here to create .mms/project.toml.\n"
    )


def _show_git_no_marker_text(root: Path) -> str:
    return (
        f"Detected via git: {_disp(str(root))}\n"
        f"No project marker (.mms/project.toml) yet.\n"
        f"  Run `mms project init` here to create one.\n"
    )


# ---------------------------------------------------------------------------
# Group + helpers
# ---------------------------------------------------------------------------


@click.group(name="project")
def project_group() -> None:
    """Project-scoped MCP management.

    Commands operate on the project containing the current working
    directory unless ``--project NAME`` is passed (where supported).
    """


def _project_payload(p: Project) -> dict:
    """Render a :class:`Project` as the JSON shape used by ``--json`` output."""
    payload = {
        "name": p.name,
        "root": str(p.root),
        "source": p.source.value,
        "marker": str(p.marker_path) if p.marker_path else None,
        "enabled": list(p.config.mcp.enabled) if p.config else [],
    }
    return payload


class _MissingIndexedProject(Exception):
    """Confirmed missing paths or non-directory roots may remove an index entry."""

    def __init__(self, *, can_reinitialize: bool = False) -> None:
        self.can_reinitialize = can_reinitialize


def _load_indexed_project(entry: state.ProjectIndexEntry) -> Project:
    """Shared classification for named lookup and prune, independent of
    pathlib's version-dependent boolean predicates. Prune validates all kept
    markers before saving anything, so an unreadable/invalid entry aborts the
    operation without partially rewriting the index.
    """
    root = Path(entry.path)
    marker = root / state.PROJECT_MARKER_RELPATH
    for path, directory in ((root, True), (marker, False)):
        try:
            mode = path.stat().st_mode
        except (FileNotFoundError, NotADirectoryError) as exc:
            can_reinitialize = False
            if not directory and isinstance(exc, FileNotFoundError):
                # Some platforms report ENOENT for a non-directory parent.
                # Do not offer init when .mms is an existing file or cannot
                # be inspected. An absent parent can be created by init.
                try:
                    can_reinitialize = stat.S_ISDIR(marker.parent.stat().st_mode)
                except FileNotFoundError:
                    can_reinitialize = True
                except OSError:
                    pass
            raise _MissingIndexedProject(can_reinitialize=can_reinitialize) from exc
        except OSError as exc:
            raise state.CorruptedConfig(path, f"cannot inspect ({type(exc).__name__})") from exc
        valid = stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)
        if not valid:
            if directory:
                raise _MissingIndexedProject()
            raise state.CorruptedConfig(path, "expected a regular marker file; repair this path")
    try:
        cfg = state.load_project_config(marker)
    except (OSError, UnicodeError) as exc:
        # Failed reads preserve the index. Disappearance detected by the
        # loader's is_file check also propagates as CorruptedConfig.
        raise state.CorruptedConfig(marker, f"cannot read ({type(exc).__name__})") from exc
    return Project(
        root=root, source=Source.MARKER, name=cfg.project.name, marker_path=marker, config=cfg
    )


def _load_named_project(entry: state.ProjectIndexEntry) -> Project:
    try:
        return _load_indexed_project(entry)
    except _MissingIndexedProject as exc:
        message = (
            f"Project '{entry.name}' indexed at {entry.path} "
            "but its root is missing or not a directory, or its marker file is missing. "
        )
        if exc.can_reinitialize:
            # Reuse the CLI's native-shell quoting and unsafe-character
            # refusal, importing only on this error path to avoid a cycle.
            from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _shell_join

            command = _shell_join(["mms", "project", "init", entry.path, "--name", entry.name])
            if command != _HINT_UNRENDERABLE:
                message += f"Recreate the marker with `{command}` (enabled MCPs will be empty), or "
        message += "run `mms project list --prune` to remove the stale registration."
        raise CodedFailure("project_missing", message) from exc


def _resolve_project_for_mutation(
    project_name: str | None, *, index: state.ProjectsIndex | None = None
) -> Project:
    """Resolve which project a mutation (enable/disable) targets.

    Without ``--project NAME``: detect from cwd; require a marker
    (init suggested otherwise). With ``--project NAME``: look up in
    the projects index and load that project's marker. A supplied ``index``
    reuses the caller's preflight snapshot; otherwise named lookup loads it.
    """
    if project_name is None:
        p = detect_project(Path.cwd())
        if p.source is not Source.MARKER:
            raise CodedFailure(
                "project_not_initialized",
                f"No project marker at {p.root} (detected via {p.source.value}). "
                "Run `mms project init` here first.",
            )
        return p

    # --project NAME path
    idx = index if index is not None else state.load_projects_index()
    matches = [entry for entry in idx.projects if entry.name == project_name]
    if not matches:
        raise CodedFailure(
            "project_not_found",
            f"Project '{project_name}' not found in {state.projects_index_path()}. "
            "Run `mms project list` to see known projects.",
        )
    if len(matches) > 1:
        raise CodedFailure(
            "project_ambiguous",
            f"Project name '{project_name}' is ambiguous ({len(matches)} matches). "
            "Use `mms project show NAME` from inside the target project root instead.",
        )
    return _load_named_project(matches[0])


def _load_index_before_project_change() -> state.ProjectsIndex:
    """Fail before writing a marker when the index cannot be read."""
    path = state.projects_index_path()
    try:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            pass  # A missing index is the supported empty-index case.
        else:
            if not stat.S_ISREG(mode):
                raise click.ClickException(
                    f"Cannot read projects index {_disp(str(path))}: not a regular file. "
                    "No project settings were written."
                )
        return state.load_projects_index()
    except state.MmsConfigError as exc:
        raise click.ClickException(f"{_disp(str(exc))}\nNo project settings were written.") from exc
    except (OSError, UnicodeError) as exc:
        raise click.ClickException(
            f"Cannot read projects index {_disp(str(path))}: {type(exc).__name__}. "
            "No project settings were written."
        ) from exc


def _failure_kind(exc: BaseException) -> str:
    """The OS error's type name, also through the saver's ``StateWriteFailed``."""
    return exc.kind if isinstance(exc, state.StateWriteFailed) else type(exc).__name__


def _save_project_change(
    proj: Project, config: state.ProjectConfig, index: state.ProjectsIndex
) -> None:
    """Save under the caller's write lock, exposing partial completion honestly."""
    updated = state.upsert_project_in_index(index, name=proj.name, path=str(proj.root))
    try:
        state.serialize_projects_index(updated)
    except (TypeError, ValueError) as exc:
        raise click.ClickException(
            f"Cannot serialize projects index {_disp(str(state.projects_index_path()))}: "
            f"{type(exc).__name__}. No project settings were written."
        ) from exc
    assert proj.marker_path is not None
    try:
        state.save_project_config(config, proj.marker_path)
    except (state.StateWriteFailed, OSError) as exc:
        # A durable write may fail after replacement; do not promise rollback.
        # The saver folds its OSError into StateWriteFailed (#1181); a raw
        # OSError is still caught for anything that raises it directly.
        raise click.ClickException(
            f"Could not confirm saving project marker {_disp(str(proj.marker_path))}: "
            f"{_failure_kind(exc)}. The projects index was not updated. "
            "Resolve the write error, inspect project settings, and rerun the same command."
        ) from exc
    try:
        state.save_projects_index(updated)
    except (state.StateWriteFailed, OSError, UnicodeError) as exc:
        raise click.ClickException(
            f"Project settings were saved to {_disp(str(proj.marker_path))}, "
            f"but saving projects index {_disp(str(state.projects_index_path()))} "
            f"could not be confirmed: {_failure_kind(exc)}. "
            "Resolve the index write error and rerun the same command to refresh it; "
            "project settings have not been rolled back."
        ) from exc


def _registry_route_entry(
    server: state.RegistryServer, *, registry_path: Path, imported_at: str
) -> dict[str, Any]:
    """Translate one registry definition into an additive STM upstream.

    The registry currently stores stdio definitions only.  Keep a private
    origin snapshot so later inspection can explain where the route came from
    without making the proxy runtime depend on the registry at call time.
    """
    original = server.model_dump(mode="json")
    return {
        "command": server.command,
        "args": list(server.args),
        "env": dict(server.env) or None,
        "prefix": server.prefix,
        "transport": "stdio",
        "compression": "auto",
        "origin": {
            "schema_version": 1,
            "source": {"kind": "mms-registry", "path": str(registry_path)},
            "imported_at": imported_at,
            "original": original,
        },
    }


def _same_registry_route(existing: object, server: state.RegistryServer) -> bool:
    """Whether an STM upstream already routes the same registry identity."""
    if not isinstance(existing, dict):
        return False
    return (
        existing.get("transport", "stdio") == "stdio"
        and existing.get("command", "") == server.command
        and existing.get("args", []) == server.args
        # ``or None`` on both sides: the route writer normalizes an empty env
        # to null, and a hand-edited ``"env": {}`` is the same identity.
        and (existing.get("env") or None) == (dict(server.env) or None)
        and existing.get("prefix") == server.prefix
    )


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


@project_group.command("init")
@click.argument(
    "path",
    required=False,
    type=click.Path(file_okay=False, path_type=Path),
)
@click.option(
    "--name", "name_opt", default=None, help="Override project name (default: dir basename)."
)
@click.option("--force", is_flag=True, help="Overwrite an existing .mms/project.toml.")
@surface_mms_state_errors
@with_write_lock
def init_cmd(path: Path | None, name_opt: str | None, force: bool) -> None:
    """Create ``<path>/.mms/project.toml`` (default path = cwd) and add to index."""
    target_root = (path or Path.cwd()).expanduser().resolve()
    if not target_root.is_dir():
        raise click.ClickException(f"Not a directory: {_disp(str(target_root))}")

    marker = target_root / state.PROJECT_MARKER_RELPATH
    if marker.is_file() and not force:
        raise click.ClickException(
            f"{_disp(str(marker))} already exists. Use --force to overwrite, or edit it directly."
        )

    project_name = name_opt or target_root.name
    cfg = state.ProjectConfig(
        project=state.ProjectMeta(name=project_name),
        mcp=state.ProjectMcp(enabled=[]),
    )
    # Read the index before writing the marker: an unreadable index would
    # otherwise fail the command after the marker exists, and the rerun then
    # refuses with "already exists" while the project stays unindexed.
    idx = state.load_projects_index()
    state.save_project_config(cfg, marker)
    try:
        state.save_projects_index(
            state.upsert_project_in_index(idx, name=project_name, path=str(target_root))
        )
    except state.StateWriteFailed as exc:
        # The marker landed; say so rather than let the rerun's "already
        # exists" be the first sign of it (#1181).
        raise exc.after(marker) from exc
    click.echo(f"Created {_disp(str(marker))}")
    click.echo(f"Indexed in {_disp(str(state.projects_index_path()))}")


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------


@project_group.command("show")
@click.argument("name", required=False)
@click.option("--json", "json_output", is_flag=True, help="Machine-readable output.")
@surface_mms_state_errors
def show_cmd(name: str | None, json_output: bool) -> None:
    """Show the detected (or named) project, with init hints when no marker."""
    if name is not None:
        idx = state.load_projects_index()
        matches = [e for e in idx.projects if e.name == name]
        if not matches:
            index_path = _disp(str(state.projects_index_path()))
            raise click.ClickException(
                f"Project '{_disp(name)}' not found in {index_path}. "
                "Run `mms project list` to see known projects."
            )
        # The index is keyed by canonical path, so two projects can share a
        # name — mirror _resolve_project_for_mutation's ambiguity error
        # instead of silently showing an arbitrary one of them.
        if len(matches) > 1:
            raise click.ClickException(
                f"Project name '{_disp(name)}' is ambiguous ({len(matches)} matches). "
                "Run `mms project show` without NAME from inside the "
                "target project root instead."
            )
        entry = matches[0]
        proj = _load_named_project(entry)
        _emit_show(proj, json_output, cwd=Path(entry.path))
        return

    cwd = Path.cwd().resolve()
    proj = detect_project(cwd)
    _emit_show(proj, json_output, cwd=cwd)


def _emit_show(proj: Project, json_output: bool, *, cwd: Path) -> None:
    if json_output:
        click.echo(_json.dumps(_project_payload(proj), indent=2))
        return

    if proj.source is Source.MARKER:
        click.echo(f"Project: {_disp(proj.name)}")
        click.echo(f"Root: {_disp(str(proj.root))}")
        click.echo("Detected via: marker")
        enabled = proj.config.mcp.enabled if proj.config else []
        if enabled:
            click.echo(f"Enabled MCPs: {_disp(', '.join(enabled))}")
        else:
            click.echo("Enabled MCPs: (none)")
            click.echo(
                "  To enable an MCP from the registry, "
                "run `mms project enable <mcp>` inside this project."
            )
        return

    if proj.source is Source.GIT:
        click.echo(_show_git_no_marker_text(proj.root), nl=False)
        return

    # Source.CWD
    click.echo(_show_no_marker_no_git_text(cwd), nl=False)


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


@project_group.command("list")
@click.option(
    "--prune", is_flag=True, help="Remove entries with missing markers or non-directory roots."
)
@click.option("--json", "json_output", is_flag=True, help="Machine-readable output.")
@surface_mms_state_errors
def list_cmd(prune: bool, json_output: bool) -> None:
    """List known projects from the index. Mark current cwd's project with ``*``."""
    cwd = Path.cwd().resolve()

    # ``--prune`` does a read-modify-write of the shared ~/.mms/projects.toml,
    # so it must hold the same cross-process write lock every other registry
    # mutator uses (#582) — otherwise two concurrent prunes interleave and the
    # loser's save drops the winner's kept entries. A plain ``list`` (no prune)
    # is read-only and stays unlocked, mirroring the ``--plan`` skip convention.
    pruned: list[state.ProjectIndexEntry] = []
    with state.write_lock(enabled=prune):
        idx = state.load_projects_index()
        if prune:
            kept: list[state.ProjectIndexEntry] = []
            for entry in idx.projects:
                try:
                    _load_indexed_project(entry)
                except _MissingIndexedProject:
                    pruned.append(entry)
                except state.CorruptedConfig as exc:
                    raise state.CorruptedConfig(
                        exc.path,
                        f"Project '{_disp(entry.name)}': prune aborted; index unchanged; {exc.reason}",
                    ) from exc
                else:
                    kept.append(entry)
            if pruned:
                new_idx = state.ProjectsIndex(schema_version=idx.schema_version, projects=kept)
                state.save_projects_index(new_idx)
                idx = new_idx

    def _is_current(entry: state.ProjectIndexEntry) -> bool:
        return Path(entry.path).resolve() == cwd

    if json_output:
        payload = {
            "projects": [
                {
                    "name": e.name,
                    "path": e.path,
                    "last_seen": e.last_seen,
                    "current": _is_current(e),
                }
                for e in idx.projects
            ],
            "pruned": [{"name": e.name, "path": e.path} for e in pruned],
        }
        click.echo(_json.dumps(payload, indent=2))
        return

    for entry in pruned:
        click.echo(f"pruned: {_disp(entry.name)} ({_disp(str(entry.path))})")
    if pruned:
        click.echo(f"Pruned {len(pruned)} stale entr{'y' if len(pruned) == 1 else 'ies'}.")
    if not idx.projects:
        click.echo("No projects indexed yet. Run `mms project init` in a project directory.")
        return
    for entry in idx.projects:
        marker = "*" if _is_current(entry) else " "
        click.echo(
            f"{marker} {_disp(entry.name)}\t{_disp(str(entry.path))}\t"
            f"(last seen {_disp(entry.last_seen)})"
        )


# ---------------------------------------------------------------------------
# enable / disable
# ---------------------------------------------------------------------------


@project_group.command("enable")
@click.argument("mcps", nargs=-1, required=True)
@click.option(
    "--project", "project_name", default=None, help="Target project (default: detect from cwd)."
)
@surface_mms_state_errors
@with_write_lock
def enable_cmd(mcps: tuple[str, ...], project_name: str | None) -> None:
    """Add MCP names to the project's enabled list."""
    index = _load_index_before_project_change()
    proj = _resolve_project_for_mutation(project_name, index=index)

    registry = state.load_registry()
    if not registry.servers:
        # PR1 graceful contract — empty registry is the dominant W1 failure
        # mode (PR2 has not landed yet). Pinned literal text per plan.
        click.echo(_REGISTRY_EMPTY_MSG, nl=False, err=True)
        raise click.exceptions.Exit(1)

    # Reject names absent from the registry: a typo would otherwise be
    # silently persisted to the enabled list and resolve to nothing at proxy
    # time, with no signal to the user. `disable` stays registry-agnostic by
    # design (its docstring: must work against an empty registry).
    unknown = [m for m in mcps if m not in registry.servers]
    if unknown:
        known = ", ".join(sorted(registry.servers))
        raise click.ClickException(
            f"Unknown MCP name(s): {_disp(', '.join(unknown))}. "
            f"Registered: {_disp(known)}. "
            "Run `mms import --apply` to add MCP definitions from host configs."
        )

    assert proj.config is not None  # _resolve_project_for_mutation guarantees MARKER
    current = list(proj.config.mcp.enabled)
    added: list[str] = []
    for mcp in mcps:
        if mcp not in current:
            current.append(mcp)
            added.append(mcp)

    new_cfg = state.ProjectConfig(
        schema_version=proj.config.schema_version,
        project=proj.config.project,
        mcp=state.ProjectMcp(enabled=current),
    )
    _save_project_change(proj, new_cfg, index)

    if added:
        click.echo(f"Enabled in '{_disp(proj.name)}': {_disp(', '.join(added))}")
    else:
        click.echo(f"No changes to '{_disp(proj.name)}' (all already enabled).")


@project_group.command("route")
@click.option("--project", "project_name", default=None, help="Route a named project.")
@click.option(
    "--config",
    "config_path",
    default=None,
    show_default=str(DEFAULT_PROXY_CONFIG),
    help="STM proxy config to update.",
)
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    help="Write additive routes (default: preview only).",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable result.")
@surface_mms_state_errors
@with_config_write_lock(
    skip=lambda kwargs: not kwargs.get("do_apply"),
    json_envelope=True,
)
def route_cmd(
    project_name: str | None,
    config_path: str | None,
    do_apply: bool,
    as_json: bool,
) -> None:
    """Preview or add the project's enabled registry MCPs to STM.

    Routing is deliberately additive. Existing entries are kept, same-name
    or prefix conflicts are reported and skipped, and source host configs are
    never pruned. Use ``mms prune`` separately after verifying the proxy.
    """
    # Lazy import avoids making the lightweight project-state module own a
    # second implementation of STM's JSON validation/atomic-save contract
    # (and a module-level import would be circular: ``cli.proxy`` resolves
    # this module lazily to register the group, #862). The path default lives in the small
    # ``cli._defaults`` module so runtime resolution and help text stay aligned.
    from memtomem_stm.cli.proxy import (
        _backup_config_snapshot,
        _config_text,
        _examine_cli_config,
        _load,
        _read_config_text,
        _save,
        _schema_validation_error,
        _schema_validation_summary,
    )

    project = _resolve_project_for_mutation(project_name)
    registry = state.load_registry()

    assert project.config is not None and project.marker_path is not None
    enabled = list(project.config.mcp.enabled)
    path = Path(resolve_cli_config_path(config_path).path)
    # The spelling is examined before it is resolved: ``resolve()`` alone drops
    # a ``..`` the OS cannot step through and would route into a sibling the
    # server never reads through this spelling (#1719).
    path, _ = _examine_cli_config(path, json_action="route" if as_json else None)
    data = _load(path, json_action="route" if as_json else None)
    if "upstream_servers" not in data:
        data["upstream_servers"] = {}
    raw_upstreams = data["upstream_servers"]
    if not isinstance(raw_upstreams, dict):
        raise CodedFailure(
            "config_invalid",
            "invalid proxy config: 'upstream_servers' must be a JSON object",
            path=str(path),
        )
    upstreams: dict[str, Any] = raw_upstreams

    planned: list[str] = []
    unchanged: list[str] = []
    skipped: list[dict[str, str]] = []
    prefix_owner: dict[str, str] = {}
    for existing_name, entry in upstreams.items():
        if isinstance(entry, dict) and isinstance(entry.get("prefix"), str):
            prefix_owner.setdefault(entry["prefix"], existing_name)

    route_entries: dict[str, dict[str, Any]] = {}
    imported_at = state.utc_now_iso()
    for name in enabled:
        server = registry.servers.get(name)
        if server is None:
            skipped.append({"name": name, "reason": "missing_from_registry"})
            continue
        existing = upstreams.get(name)
        if existing is not None:
            if _same_registry_route(existing, server):
                unchanged.append(name)
            else:
                skipped.append({"name": name, "reason": "name_conflict"})
            continue
        owner = prefix_owner.get(server.prefix)
        if owner is not None:
            skipped.append(
                {"name": name, "reason": "prefix_conflict", "detail": f"owned by {owner}"}
            )
            continue
        route_entries[name] = _registry_route_entry(
            server, registry_path=state.registry_path().resolve(), imported_at=imported_at
        )
        planned.append(name)
        prefix_owner[server.prefix] = name

    payload: dict[str, Any] = {
        "action": "route",
        "ok": True,
        "mode": "apply" if do_apply else "preview",
        "project": project.name,
        "config_path": str(path),
        "planned": planned,
        "unchanged": unchanged,
        "skipped": skipped,
        "applied": [],
    }

    if do_apply and planned:
        for name, entry in route_entries.items():
            upstreams[name] = entry
        validation_error = _schema_validation_error(data)
        if validation_error is not None:
            # The terminal keeps the detailed message; the document carries the
            # location-and-type summary, since a validation ``msg`` can quote
            # the rejected value (the duplicate-prefix check names the prefix).
            raise CodedFailure(
                "result_invalid",
                f"routing would produce an invalid proxy config ({validation_error}); "
                "nothing written",
                json_message=(
                    "routing would produce an invalid proxy config "
                    f"({_schema_validation_summary(data)}); nothing written"
                ),
                path=str(path),
            )
        _config_text(path, data)  # before the backup, which a refused save would leave behind
        backup: Path | None = None
        if path.exists():
            # Guarded like the first read in `_load` (#1095).
            backup = _backup_config_snapshot(
                path, _read_config_text(path, json_action="route" if as_json else None)
            )
        _save(path, data)
        payload["applied"] = list(planned)
        if backup is not None:
            payload["backup"] = str(backup)

    if as_json:
        click.echo(_json_dumps(payload, indent=2, ensure_ascii=False))
        return

    # Everything below prints AFTER the `_save` above, and every value is
    # registry- or config-derived, so an unrenderable one here would be a
    # mutate-then-crash (#757).
    mode = "Apply" if do_apply else "Preview"
    click.echo(f"{mode} project routes for '{_disp(project.name)}' -> {_disp(str(path))}")
    if planned:
        verb = "Added" if do_apply else "Would add"
        click.echo(f"  {verb}: {_disp(', '.join(planned))}")
    if unchanged:
        click.echo(f"  Already routed: {_disp(', '.join(unchanged))}")
    for item in skipped:
        detail = f" ({_disp(str(item['detail']))})" if item.get("detail") else ""
        click.echo(f"  Skipped {_disp(str(item['name']))}: {_disp(str(item['reason']))}{detail}")
    if not planned and not unchanged and not skipped:
        click.echo("  No enabled MCPs. Run `mms project enable <name> ...` first.")
    if not do_apply and planned:
        click.echo("Run again with --apply to write these additive routes.")
    elif do_apply and planned:
        click.echo("Run `mms doctor` and call the prefixed tool to verify routing.")


@project_group.command("disable")
@click.argument("mcps", nargs=-1, required=True)
@click.option(
    "--project", "project_name", default=None, help="Target project (default: detect from cwd)."
)
@surface_mms_state_errors
@with_write_lock
def disable_cmd(mcps: tuple[str, ...], project_name: str | None) -> None:
    """Remove MCP names from the project's enabled list.

    Runs against the project state only — does not consult the registry,
    so disable works even when the registry is empty.
    """
    index = _load_index_before_project_change()
    proj = _resolve_project_for_mutation(project_name, index=index)

    assert proj.config is not None
    current = list(proj.config.mcp.enabled)
    removed: list[str] = []
    for mcp in mcps:
        if mcp in current:
            current.remove(mcp)
            removed.append(mcp)

    new_cfg = state.ProjectConfig(
        schema_version=proj.config.schema_version,
        project=proj.config.project,
        mcp=state.ProjectMcp(enabled=current),
    )
    _save_project_change(proj, new_cfg, index)

    if removed:
        click.echo(f"Disabled in '{_disp(proj.name)}': {_disp(', '.join(removed))}")
    else:
        click.echo(
            f"No changes to '{_disp(proj.name)}' (none of {_disp(', '.join(mcps))} were enabled)."
        )
