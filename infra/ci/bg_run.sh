#!/usr/bin/env bash
# Start or wait for a named background task without holding GitHub Actions step stdout open.
set -euo pipefail

action="${1:-}"
name="${2:-}"
if [[ -z "$action" || -z "$name" ]]; then
  echo "Usage: $0 <start|wait> <name> [command...]" >&2
  exit 2
fi
shift 2

log="/tmp/bg-${name}.log"
rc="/tmp/bg-${name}.rc"
pid_file="/tmp/bg-${name}.pid"

case "$action" in
  start)
    rm -f "$log" "$rc" "${rc}.tmp" "$pid_file"
    nohup bash -euo pipefail -c '
      rc_file="$1"
      shift
      trap '\''code=$?; printf "%s\n" "$code" > "${rc_file}.tmp" && mv "${rc_file}.tmp" "$rc_file"'\'' EXIT
      "$@"
    ' _ "$rc" "$@" </dev/null >"$log" 2>&1 &
    echo "$!" > "$pid_file"
    ;;
  wait)
    pid=$(cat "$pid_file")
    while [[ ! -f "$rc" ]]; do
      if ! kill -0 "$pid" 2>/dev/null; then
        [[ -f "$rc" ]] && break
        echo "Background task '$name' exited without writing status:" >&2
        cat "$log" >&2 || true
        exit 1
      fi
      sleep 0.2
    done
    code=$(cat "$rc")
    if [[ "$code" != "0" ]]; then
      echo "Background task '$name' failed (exit $code):" >&2
      cat "$log" >&2 || true
      exit "$code"
    fi
    ;;
  *)
    echo "Unknown action: $action" >&2
    exit 2
    ;;
esac
