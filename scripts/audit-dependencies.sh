#!/usr/bin/env bash
set -euo pipefail

scope="${1:-}"
requirements="$(mktemp "${TMPDIR:-/tmp}/memtomem-stm-audit.XXXXXX")"
trap 'rm -f "$requirements"' EXIT

# Advisories with no fixed release, so no lock change can clear them.
# orjson (PYSEC-2026-4403, -4405, -4406): every release through 3.13.0 is
# affected. orjson is not a runtime dependency; it enters only through the
# `langchain` extra (langsmith, langgraph-sdk), and src/ never imports it.
# The runtime scope keeps no ignores, so orjson reaching the runtime closure
# still fails the gate. Remove these IDs once orjson ships a fixed release,
# and in the same change bump the lock to it and add an `orjson>=<fixed>` floor
# to the `langchain` extra in pyproject.toml: the lock covers only this repo,
# so without the floor a user installing the extra can still resolve an
# affected orjson.
extras_ignores=(
  --ignore-vuln PYSEC-2026-4403
  --ignore-vuln PYSEC-2026-4405
  --ignore-vuln PYSEC-2026-4406
)

ignore_args=()
case "$scope" in
  runtime)
    export_args=(--no-dev)
    ;;
  extras)
    export_args=(--no-dev --all-extras)
    ignore_args=(${extras_ignores[@]+"${extras_ignores[@]}"})
    ;;
  dev)
    export_args=(--all-groups --all-extras)
    ignore_args=(${extras_ignores[@]+"${extras_ignores[@]}"})
    ;;
  *)
    echo "usage: $0 {runtime|extras|dev}" >&2
    exit 2
    ;;
esac

uv export --quiet --locked --no-emit-project "${export_args[@]}" -o "$requirements"
# Arrays that can be empty are read with the `${arr[@]+...}` form: on bash 3.2,
# `set -u` rejects a plain read of an empty array (ignore_args under runtime, and
# both arrays under every scope once the IDs above are removed).
uv run --frozen --group audit pip-audit \
  --require-hashes --disable-pip --strict --requirement "$requirements" \
  ${ignore_args[@]+"${ignore_args[@]}"}
