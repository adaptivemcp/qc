#!/usr/bin/env bash
# Run the MCP server conformance harness against QC's real HTTP server.
#
# QC's HTTP transport requires a bearer token and the harness has no header option, so the
# server sits behind `bearer_proxy.py`. Everything is throwaway: a fresh project root, a
# token generated per run, and both ports chosen by the OS — a developer machine may
# already have 8765 or 3001 taken, and a fixed port would make this fail for the wrong
# reason.
#
#   bash tools/conformance/run.sh
#
# Blocking, and part of `tools/ci/plan.yml` (job `conformance`). A scenario that starts
# passing while still listed in the baseline fails the run, so the file cannot silently
# shrink; a new unexpected failure fails it too.
set -euo pipefail
cd "$(dirname "$0")/../.."

HARNESS="@modelcontextprotocol/conformance@0.1.16"
BASELINE="tools/conformance/conformance-baseline.yml"

root="$(mktemp -d)"
server_pid=""
proxy_pid=""
cleanup() {
  [[ -n "$proxy_pid" ]] && kill "$proxy_pid" 2>/dev/null || true
  [[ -n "$server_pid" ]] && kill "$server_pid" 2>/dev/null || true
  rm -rf "$root"
}
trap cleanup EXIT

free_port() {
  python - "$@" <<'PY'
import socket, sys
family = socket.AF_INET6 if len(sys.argv) > 1 and sys.argv[1] == "6" else socket.AF_INET
with socket.socket(family, socket.SOCK_STREAM) as sock:
    sock.bind(("::1" if family is socket.AF_INET6 else "127.0.0.1", 0))
    print(sock.getsockname()[1])
PY
}

upstream_port="$(free_port)"
proxy_port="$(free_port)"

uv run qc init --root "$root" >/dev/null

# Enable the HTTP transport on a free port and take the token from the environment, so it
# never appears in the process list or on disk.
python - "$root/qc.toml" "$upstream_port" <<'PY'
import pathlib, sys

path, port = pathlib.Path(sys.argv[1]), sys.argv[2]
text = path.read_text()
block = "[mcp.http]\nenabled = false\nhost = \"127.0.0.1\"\nport = 8765\nrequire_auth = true"
if block not in text:
    raise SystemExit("qc.toml has no default [mcp.http] block to replace")
path.write_text(
    text.replace(
        block,
        f'[mcp.http]\nenabled = true\nhost = "127.0.0.1"\nport = {port}\n'
        'require_auth = true\nauth_token_ref = "env:QC_MCP_HTTP_TOKEN"',
    )
)
PY

export QC_MCP_HTTP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"

uv run qc mcp --transport http --root "$root" >"$root/server.log" 2>&1 &
server_pid=$!

uv run python tools/conformance/bearer_proxy.py \
  --listen "127.0.0.1:$proxy_port" --upstream "http://127.0.0.1:$upstream_port" \
  >"$root/proxy.log" 2>&1 &
proxy_pid=$!

if ! timeout 90 bash -c "until curl -sf -X POST http://127.0.0.1:$proxy_port/mcp \
  -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' \
  -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-06-18\",\"capabilities\":{},\"clientInfo\":{\"name\":\"ci\",\"version\":\"0\"}}}' >/dev/null; do sleep 1; done"; then
  echo "server never became ready" >&2
  cat "$root/server.log" >&2 || true
  exit 1
fi

npx -y "$HARNESS" server \
  --url "http://127.0.0.1:$proxy_port/mcp" \
  --expected-failures "$BASELINE" \
  --output-dir conformance-results
