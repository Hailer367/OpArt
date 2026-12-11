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

# OpArt's ARTEX changes (the /model Telegram buttons) ship as a patch so the
# checkout stays upstream. Re-applying is skipped when it is already in.
PATCH="$DIR/patches/artex-opart.patch"
ARTEX="$DIR/repos/ARTEX"
if [ -f "$PATCH" ] && [ -d "$ARTEX" ]; then
  if git -C "$ARTEX" apply --reverse --check "$PATCH" >/dev/null 2>&1; then
    :
  elif git -C "$ARTEX" apply --check "$PATCH" >/dev/null 2>&1; then
    git -C "$ARTEX" apply "$PATCH" && echo "applied $(basename "$PATCH") to ARTEX"
  elif [ -n "$(git -C "$ARTEX" status --porcelain)" ]; then
    echo "warning: ARTEX has local changes and $PATCH does not apply cleanly." >&2
    echo "         Reset it with: git -C \"$ARTEX\" checkout -- .   then rerun ./start" >&2
  else
    echo "warning: $PATCH does not apply to the current ARTEX checkout (upstream changed?)" >&2
  fi
fi

export PATH="$HOME/.bun/bin:$PATH"
if ! command -v bun >/dev/null 2>&1; then
  echo "bun not found: installing it ..."
  curl -fsSL https://bun.com/install | bash
  export PATH="$HOME/.bun/bin:$PATH"
fi
cd "$DIR" && bun install
echo "repositories ready under $DIR/repos"
