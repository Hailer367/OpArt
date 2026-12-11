#!/usr/bin/env bash
# Start the share relay and its public tunnel (agent side; needs cloudflared
# and bun). Prints the URL and secret to hand to the machine that shares itself.
set -euo pipefail
DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PATH="$HOME/.bun/bin:$PATH"
PORT=${SHARE_PORT:-4099}
SECRET=${SHARE_SECRET:-$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)}
mkdir -p "$DIR/logs" "$DIR/bin" "$DIR/run"

CLOUDDLED="$DIR/bin/cloudflared"
if [ ! -x "$CLOUDDLED" ]; then
  echo "downloading cloudflared ..."
  curl -fsSL -o "$CLOUDDLED" https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
  chmod +x "$CLOUDDLED"
fi

SHARE_PORT=$PORT SHARE_SECRET=$SECRET nohup bun run "$DIR/share/relay.ts" > "$DIR/logs/relay.log" 2>&1 &
echo $! > "$DIR/run/relay.pid" 2>/dev/null || true
nohup "$CLOUDDLED" tunnel --url "http://127.0.0.1:$PORT" --no-autoupdate > "$DIR/logs/tunnel.log" 2>&1 &
echo $! > "$DIR/run/tunnel.pid" 2>/dev/null || true

URL=""
for _ in $(seq 1 40); do
  URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$DIR/logs/tunnel.log" 2>/dev/null | head -1 || true)
  [ -n "$URL" ] && break
  sleep 1
done
[ -n "$URL" ] || { echo "no tunnel URL yet, see logs/tunnel.log" >&2; exit 1; }

echo "relay:  $URL"
echo "secret: $SECRET"
echo
echo "on the machine to share:"
echo "  ./start share $URL $SECRET"
