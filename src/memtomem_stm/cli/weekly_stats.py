"""Read-only, tool-level summary for the current UTC date and the six preceding it."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import click

from memtomem_stm.cli._display import _disp
from memtomem_stm.proxy.config import ProxyConfig
from memtomem_stm.proxy.metrics_store import _cache_cell, _finite, _rollup_coverage
from memtomem_stm.utils.json_out import dumps_for_stdout
from memtomem_stm.utils.redact import exception_summary


def weekly_report(cfg: ProxyConfig, tool: str | None, source: str | None, today: date) -> dict:
    first = today - timedelta(days=6)
    after = today + timedelta(days=1)
    days = (first.isoformat(), after.isoformat())
    epochs = tuple(datetime.combine(day, time(), UTC).timestamp() for day in (first, after))
    rows: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    hook_counts: dict[tuple[str, str], int] = defaultdict(int)
    errors: dict[str, str] = {}
    available: dict[str, bool] = {}
    tool_clause = "" if tool is None else " AND tool = ?"
    tool_params = () if tool is None else (tool,)

    def read(path: Path, table: str, *, daily: bool = False) -> list[tuple]:
        available[table] = False
        try:
            resolved = path.expanduser().resolve()
            if not resolved.exists():
                return []
            with closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                cols = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if not cols:
                    return []
                window = "day >= ? AND day < ?" if daily else "created_at >= ? AND created_at < ?"
                params = days if daily else epochs
                if table == "proxy_metrics":
                    origin = "source" if "source" in cols else "'mcp'"
                    known = (
                        "compression_accounting = 'initial_response_v1'"
                        if "compression_accounting" in cols
                        else "0"
                    )
                    if "is_error" in cols:
                        known += " AND is_error = 0"
                    fields = (
                        f"{origin}, COUNT(*), SUM(CASE WHEN {known} THEN "
                        f"{_finite('original_chars')} - {_finite('compressed_chars')} END)"
                    )
                    group = "GROUP BY 1, 2, 3"
                elif table == "progressive_reads":
                    if "is_initial" not in cols:
                        return []
                    fields, group = "COUNT(*)", "GROUP BY 1, 2"
                    window += " AND is_initial = 0"
                else:
                    # Daily cache and selection buckets. Add the integer cells in Python.
                    fields = "hits" if table == "proxy_cache_daily" else "reads"
                    group = ""
                result = db.execute(
                    f"SELECT server, tool, {fields} FROM {table} "
                    f"WHERE {window}{tool_clause} {group}",
                    (*params, *tool_params),
                ).fetchall()
                if table == "proxy_metrics":
                    # A trim moves rows to the daily table. Read both in this
                    # transaction so a concurrent trim cannot omit or double a call.
                    available["proxy_metrics_daily"] = _rollup_coverage(db) is not None
                    if available["proxy_metrics_daily"]:
                        result.extend(
                            db.execute(
                                "SELECT server, tool, source, calls, "
                                "CASE WHEN classified_calls > 0 AND unclassified_calls = 0 AND errors = 0 "
                                "THEN legacy_original_chars - legacy_compressed_chars END "
                                "FROM proxy_metrics_daily WHERE day >= ? AND day < ?" + tool_clause,
                                (*days, *tool_params),
                            )
                        )
                available[table] = True
                return result
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            errors[table] = exception_summary(exc)
            return []

    for server, name, origin, count, saved in read(cfg.metrics.db_path, "proxy_metrics"):
        if source and source != origin:
            continue
        if origin == "hook":
            hook_counts[server, name] += _cache_cell(count)
        elif origin == "mcp":
            row = rows[server, name]
            row["recorded_calls"] = row.get("recorded_calls", 0) + _cache_cell(count)
            if saved is not None:
                row["initial_text_chars_saved"] = row.get("initial_text_chars_saved", 0) + int(
                    saved
                )

    if source != "hook":
        for table, path, metric, daily in (
            ("proxy_cache_daily", cfg.metrics.db_path, "cache_hits", True),
            ("progressive_reads", cfg.progressive_reads.db_path, "read_more", False),
            ("selective_reads_daily", cfg.progressive_reads.db_path, "select_chunks", True),
        ):
            for server, name, count in read(path, table, daily=daily):
                value = _cache_cell(count)
                if value:
                    row = rows[server, name]
                    row[metric] = row.get(metric, 0) + value

    tools: list[dict[str, Any]] = []
    for (server, name), values in rows.items():
        calls = values.get("recorded_calls", 0) + values.get("cache_hits", 0)
        tools.append(
            {
                "server": server,
                "tool": name,
                "observed_calls": calls,
                "initial_text_chars_saved": values.get("initial_text_chars_saved"),
                "cache_hits": values.get("cache_hits", 0)
                if available["proxy_cache_daily"]
                else None,
                "read_more": values.get("read_more", 0) if available["progressive_reads"] else None,
                "select_chunks": values.get("select_chunks", 0)
                if available["selective_reads_daily"]
                else None,
            }
        )
    tools.sort(key=lambda r: (-r["observed_calls"], r["server"], r["tool"]))
    hooks: list[dict[str, Any]] = [
        {"server": server, "tool": name, "observations": count}
        for (server, name), count in hook_counts.items()
    ]
    hooks.sort(key=lambda r: (-r["observations"], r["server"], r["tool"]))
    return {
        "start_utc": days[0],
        "through_utc": today.isoformat(),
        "mcp": tools,
        "hook": hooks,
        "available": available,
        "errors": errors,
    }


def show_week(
    cfg: ProxyConfig, tool: str | None, source: str | None, status: str, as_json: bool
) -> None:
    report = weekly_report(cfg, tool, source, datetime.now(UTC).date())
    report.update(config_status=status, tool_filter=tool, source_filter=source)
    if as_json:
        click.echo(dumps_for_stdout(report, indent=2))
        return
    click.echo(f"Recorded activity, {report['start_utc']} through {report['through_utc']} (UTC)")
    if status == "invalid":
        click.echo("Invalid proxy config. Run mms config validate to check the selected file.")
    for table, error in report["errors"].items():
        click.echo(f"Could not read {table} ({error}).")

    def figure(n: int | None) -> str:
        return "n/a" if n is None else f"{n:,}"

    if source != "hook":
        click.echo("MCP tools — recorded calls and cache hits")
        for row in report["mcp"]:
            click.echo(
                f"  {_disp(row['server'])} / {_disp(row['tool'])}: {figure(row['observed_calls'])} calls, "
                f"{figure(row['initial_text_chars_saved'])} initial text chars saved, "
                f"{figure(row['cache_hits'])} upstream calls avoided, "
                f"{figure(row['read_more'])} read_more, {figure(row['select_chunks'])} select_chunks"
            )
        if not report["mcp"]:
            if not cfg.upstream_servers:
                click.echo("Choose an upstream with mms add --import and register your client.")
            if not cfg.metrics.enabled:
                click.echo("Enable proxy metrics in the active config to record calls.")
            click.echo(
                "No MCP activity recorded for this selection. In your client, ask for a "
                "read-only tool through STM using its configured prefix, then rerun this report."
            )
    if source != "mcp":
        click.echo("Native hook observations")
        for row in report["hook"]:
            click.echo(f"  {_disp(row['server'])} / {_disp(row['tool'])}: {row['observations']}")
        if not report["hook"]:
            click.echo("  No hook observations recorded for this selection.")
