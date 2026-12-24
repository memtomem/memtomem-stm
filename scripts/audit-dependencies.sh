#!/usr/bin/env bash
set -euo pipefail

scope="${1:-}"
requirements="$(mktemp "${TMPDIR:-/tmp}/memtomem-stm-audit.XXXXXX")"
trap 'rm -f "$requirements"' EXIT

# Advisories that no lock change can clear at the time (no fixed release, and
# no release of the packages that depend on it without it) go here as
# `--ignore-vuln <ID>` pairs for the extras and dev scopes, each with the
# condition that removes it. The runtime scope takes no ignores. The list is
# empty: the locked closure holds no package with such an advisory.
extras_ignores=()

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
# both arrays under every scope while the list above is empty).
uv run --frozen --group audit pip-audit \
  --require-hashes --disable-pip --strict --requirement "$requirements" \
  ${ignore_args[@]+"${ignore_args[@]}"}
