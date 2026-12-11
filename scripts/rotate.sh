#!/usr/bin/env bash
# Rotate the host exit IP through the bundled OP checkout.
# This is the same command the sidecar runs when a provider answer is a limit.
set -euo pipefail
DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
exec "$DIR/repos/OP/start" rotate "$@"
