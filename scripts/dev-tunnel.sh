#!/usr/bin/env bash
#
# Run the agent locally and expose it on a public URL, so TrustAI can reach it
# without a deploy. Ctrl-C stops both the server and the tunnel.
#
#   ./scripts/dev-tunnel.sh
#
# SECURITY: the tunnel URL is public and unauthenticated. Anyone who has it can
# POST to /agui/run and spend your Anthropic credits. The URL is random and
# short-lived, but it is not a secret — don't post it anywhere public, and stop
# the tunnel when you're done testing.

set -euo pipefail

cd "$(dirname "$0")/.."

PORT="${PORT:-8000}"
TUNNEL_LOG="$(mktemp -t cloudflared)"

for tool in ./.venv/bin/uvicorn cloudflared; do
    command -v "$tool" >/dev/null 2>&1 || [ -x "$tool" ] || {
        echo "error: $tool not found" >&2
        exit 1
    }
done

if [ ! -f .env ]; then
    echo "error: no .env found. Copy .env.example and add your key:" >&2
    echo "  cp .env.example .env" >&2
    exit 1
fi

set -a
# shellcheck disable=SC1091
source .env
set +a

if [ -z "${ANTHROPIC_API_KEY:-}" ]; then
    echo "error: ANTHROPIC_API_KEY is empty in .env" >&2
    exit 1
fi

SERVER_PID=""
TUNNEL_PID=""

cleanup() {
    echo ""
    echo "Shutting down..."
    [ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null || true
    [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null || true
    rm -f "$TUNNEL_LOG"
}
trap cleanup EXIT INT TERM

echo "Starting agent on port $PORT..."
./.venv/bin/uvicorn agui_server:app --host 127.0.0.1 --port "$PORT" --log-level warning &
SERVER_PID=$!

for _ in $(seq 1 30); do
    if curl -sf "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
        break
    fi
    kill -0 "$SERVER_PID" 2>/dev/null || {
        echo "error: the server exited during startup" >&2
        exit 1
    }
    sleep 0.5
done

curl -sf "http://127.0.0.1:$PORT/health" >/dev/null || {
    echo "error: the server never became healthy" >&2
    exit 1
}
echo "  local:  http://127.0.0.1:$PORT"

echo "Opening tunnel..."
cloudflared tunnel --url "http://127.0.0.1:$PORT" >"$TUNNEL_LOG" 2>&1 &
TUNNEL_PID=$!

PUBLIC_URL=""
for _ in $(seq 1 60); do
    PUBLIC_URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$TUNNEL_LOG" | head -1 || true)"
    [ -n "$PUBLIC_URL" ] && break
    kill -0 "$TUNNEL_PID" 2>/dev/null || {
        echo "error: cloudflared exited. Log:" >&2
        cat "$TUNNEL_LOG" >&2
        exit 1
    }
    sleep 0.5
done

if [ -z "$PUBLIC_URL" ]; then
    echo "error: no tunnel URL after 30s. Log:" >&2
    cat "$TUNNEL_LOG" >&2
    exit 1
fi

echo "  public: $PUBLIC_URL"
echo ""
echo "Point TrustAI at:  $PUBLIC_URL/agui/run"
echo "Health check:      $PUBLIC_URL/health"
echo ""
echo "This URL is public and unauthenticated. Ctrl-C to stop."

wait "$SERVER_PID"
