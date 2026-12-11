#!/usr/bin/env bash
set -euo pipefail

scope="${1:-}"
requirements="$(mktemp "${TMPDIR:-/tmp}/memtomem-stm-audit.XXXXXX")"
trap 'rm -f "$requirements"' EXIT

case "$scope" in
  runtime)
    export_args=(--no-dev)
    ;;
  extras)
    export_args=(--no-dev --all-extras)
    ;;
  dev)
    export_args=(--all-groups --all-extras)
    ;;
  *)
    echo "usage: $0 {runtime|extras|dev}" >&2
    exit 2
    ;;
esac

# Advisories accepted until a fixed release exists. Each entry names the
# package, the condition for removing it, and the tracking issue. Keep this
# list empty whenever possible: an entry silences the gate for that ID only
# (pip-audit also matches it against a finding's aliases).
#
# After ignore_review_by (YYYYMMDD, UTC) the script stops passing these IDs
# to pip-audit, so an exception cannot outlive its reason unnoticed: remove it
# or renew the date on purpose.
ignore_review_by=20270131
ignored_vulns=(
  # orjson, transitive via the langchain extra (langgraph-sdk, langsmith).
  # The locked 3.11.8 is affected by all three; as of 2026-12-11 OSV lists no
  # fixed version and 3.13.0 (latest) is still affected. To remove: run
  # `uv lock --upgrade-package orjson`, check uv.lock resolved a fixed
  # version, delete these lines, and confirm `extras` passes. Tracking: #1759.
  PYSEC-2026-4403
  PYSEC-2026-4405
  PYSEC-2026-4406
)
# The ${x[@]+...} expansions keep an empty list working under `set -u` on
# bash < 4.4 (macOS /bin/bash).
ignore_args=()
if ((${#ignored_vulns[@]} > 0)); then
  # A failed date lookup or a malformed review date must not keep the list
  # alive: the script audits without it instead.
  today="$(date -u +%Y%m%d 2>/dev/null)" || today=""
  if [[ ! "$ignore_review_by" =~ ^[0-9]{8}$ ]]; then
    echo "$0: ignore_review_by is not YYYYMMDD; auditing without the ignore list" >&2
  elif [[ ! "$today" =~ ^[0-9]{8}$ ]]; then
    echo "$0: could not read today's UTC date; auditing without the ignore list" >&2
  elif ((10#$today > 10#$ignore_review_by)); then
    echo "$0: ignore list expired on $ignore_review_by; auditing without it" >&2
  else
    for vuln in "${ignored_vulns[@]}"; do
      ignore_args+=(--ignore-vuln "$vuln")
    done
  fi
fi

uv export --quiet --locked --no-emit-project "${export_args[@]}" -o "$requirements"
uv run --frozen --group audit pip-audit \
  --require-hashes --disable-pip --strict ${ignore_args[@]+"${ignore_args[@]}"} --requirement "$requirements"
