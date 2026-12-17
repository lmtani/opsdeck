#!/usr/bin/env bash
# What `uv tool install` gets: builds the wheel, installs it outside the clone
# and checks that it serves. Like `uv tool install`, it resolves the
# dependencies afresh (no lock).
#
# Usage: scripts/check-package.sh [--service]
#   PORT=8790   where the installed copy listens (the service check uses PORT+1)
#
# Nothing of yours is touched: the tool goes to a temporary directory (an
# installed `opsdeck` stays as it is), with its own data directory.
#
# --service also installs the background service for real (systemd user unit
# on Linux, launchd agent on macOS), checks that it answers and removes it.
# There is one service per user, so it refuses to run when one is installed.
set -euo pipefail

service=false
case "${1:-}" in
  "") ;;
  --service) service=true ;;
  *) echo "usage: $0 [--service]" >&2; exit 2 ;;
esac

root="$(cd "$(dirname "$0")/.." && pwd)"
port="${PORT:-8790}"
service_port=$((port + 1))
work="$(mktemp -d)"
server=""
installed_service=false

cleanup() {
  [[ -n "$server" ]] && kill "$server" 2>/dev/null || true
  if $installed_service; then
    OPSDECK_DATA_DIR="$work/service-data" "$work/bin/opsdeck" service uninstall || true
  fi
  rm -rf "$work"
}
trap cleanup EXIT

answers() { curl -sf -o /dev/null "http://127.0.0.1:$1$2"; }

wait_for() {
  for _ in $(seq 60); do
    answers "$1" /api/health && return 0
    sleep 1
  done
  echo "nothing answered on port $1 after 60 s" >&2
  return 1
}

for taken in "$port" $($service && echo "$service_port"); do
  if answers "$taken" /api/health; then
    echo "port $taken is already answering; choose another with PORT=" >&2
    exit 1
  fi
done

case "$(uname -s)" in
  Darwin) service_file="$HOME/Library/LaunchAgents/io.github.lmtani.opsdeck.plist" ;;
  *) service_file="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/opsdeck.service" ;;
esac
if $service && [[ -e "$service_file" ]]; then
  echo "an OpsDeck service is already installed ($service_file): this check would replace and then" >&2
  echo "remove it. Run it where none is installed, or run \`opsdeck service uninstall\` first." >&2
  exit 1
fi

echo "== build"
uv build --project "$root" --out-dir "$work/dist"

echo "== install outside the clone"
export UV_TOOL_DIR="$work/tools" UV_TOOL_BIN_DIR="$work/bin"
cd "$work"
uv tool install "$work"/dist/*.whl
opsdeck="$work/bin/opsdeck"
"$opsdeck" --version
python3 -c "import platform; print(platform.system(), platform.machine())"

echo "== serve"
export OPSDECK_DATA_DIR="$work/data"
"$opsdeck" info
"$opsdeck" --port "$port" &
server=$!
wait_for "$port"
for path in / /js/main.js /css/app.css /manifest.json; do
  answers "$port" "$path" || { echo "missing $path" >&2; exit 1; }
done
test -f "$OPSDECK_DATA_DIR/opsdeck.db"
kill "$server"; wait "$server" 2>/dev/null || true; server=""

if $service; then
  echo "== service"
  export OPSDECK_DATA_DIR="$work/service-data"
  installed_service=true
  "$opsdeck" service install --port "$service_port"
  wait_for "$service_port"
  curl -sf "http://127.0.0.1:$service_port/api/version" | grep -q '"service":true'
  "$opsdeck" service status
  "$opsdeck" service restart
  wait_for "$service_port"
  "$opsdeck" service uninstall
  installed_service=false
  test ! -e "$service_file"
  sleep 2
  if answers "$service_port" /api/health; then
    echo "the service still answers after being uninstalled" >&2
    exit 1
  fi
fi

echo "== ok"
