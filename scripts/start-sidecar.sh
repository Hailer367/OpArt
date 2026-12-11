#!/usr/bin/env bash
# Start the ARTEX <-> OpenCode sidecar on the host.
#
# It serves an OpenAI-compatible endpoint on SIDECAR_HOST:SIDECAR_PORT
# (default 127.0.0.1:4095) backed by @opencode/ai from the local checkout.
# Add it to ARTEX as an LLM profile with format "openai" and base URL
# http://127.0.0.1:4095/v1 .
set -euo pipefail
DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PATH="$HOME/.bun/bin:$PATH"
cd "$DIR"
# Everything the sidecar needs is in this directory; install only when the
# checkout is fresh (the lockfile makes it reproducible).
if [ ! -d node_modules ]; then
  bun install --frozen-lockfile
fi
exec bun run sidecar/src/index.ts
