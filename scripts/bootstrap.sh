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

# OpArt's changes to the upstream checkouts ship as patches so they stay
# upstream. Re-applying is skipped when a patch is already in.
apply_patch() {
  local repo="$DIR/repos/$1" patch="$DIR/patches/$2"
  [ -f "$patch" ] && [ -d "$repo" ] || return 0
  if git -C "$repo" apply --reverse --check "$patch" >/dev/null 2>&1; then
    return 0
  elif git -C "$repo" apply --check "$patch" >/dev/null 2>&1; then
    git -C "$repo" apply "$patch" && echo "applied $2 to $1"
  elif [ -n "$(git -C "$repo" status --porcelain)" ]; then
    echo "warning: $1 has local changes and $2 does not apply cleanly." >&2
    echo "         Reset it with: git -C \"$repo\" checkout -- .   then rerun ./start" >&2
  else
    echo "warning: $2 does not apply to the current $1 checkout (upstream changed?)" >&2
  fi
}
apply_patch ARTEX artex-opart.patch
apply_patch opencode opencode-opart.patch

export PATH="$HOME/.bun/bin:$PATH"
if ! command -v bun >/dev/null 2>&1; then
  echo "bun not found: installing it ..."
  curl -fsSL https://bun.com/install | bash
  export PATH="$HOME/.bun/bin:$PATH"
fi
cd "$DIR" && bun install
# The OpenCode server (model source "opencode") runs from its own checkout.
( cd "$DIR/repos/opencode" && bun install --silent )
echo "repositories ready under $DIR/repos"
