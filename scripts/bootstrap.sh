#!/usr/bin/env bash
# Fetch the repositories this tool drives into repos/ and install the
# sidecar's dependencies. Run once on a new device; ./start runs it
# automatically when repos/ is missing.
set -euo pipefail
DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
mkdir -p "$DIR/repos"

clone() {
  [ -d "$DIR/repos/$1" ] && return 0
  echo "cloning $1 ..."
  git clone --depth 1 "$2" "$DIR/repos/$1"
}

clone ARTEX    https://github.com/BaaRai/ARTEX
clone opencode https://github.com/anomalyco/opencode
clone OP       https://github.com/Hailer367/OP

export PATH="$HOME/.bun/bin:$PATH"
if ! command -v bun >/dev/null 2>&1; then
  echo "bun not found: installing it ..."
  curl -fsSL https://bun.com/install | bash
  export PATH="$HOME/.bun/bin:$PATH"
fi
cd "$DIR" && bun install
echo "repositories ready under $DIR/repos"
