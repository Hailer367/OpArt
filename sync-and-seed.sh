#!/usr/bin/env bash
# Re-sync the free-model roster and (optionally) push it into ARTEX.
#
#   ./sync-and-seed.sh            # sync only, print drift
#   ARTEX_URL=http://127.0.0.1:8787 ARTEX_TOKEN=<jwt> ./sync-and-seed.sh --apply
#   ./sync-and-seed.sh --check    # exit 1 when the free set changed (cron/CI)
#
# Env: OPENCODE_API_KEY  (default "public", same as a signed-out opencode)
#      ARTEX_URL, ARTEX_TOKEN  (Bearer JWT from a logged-in ARTEX session)
set -uo pipefail
cd "$(dirname "$0")"

APPLY=0
CHECK_ARG=""
for a in "$@"; do
  case "$a" in
    --apply) APPLY=1 ;;
    --check) CHECK_ARG="--check" ;;
    *) echo "unknown arg: $a" >&2; exit 2 ;;
  esac
done

rc=0
# shellcheck disable=SC2086
python3 sync_free_models.py $CHECK_ARG || rc=$?
if [ -n "$CHECK_ARG" ]; then exit $rc; fi
[ $rc -eq 0 ] || exit $rc

if [ "$APPLY" = 1 ]; then
  python3 seed_artex.py --apply
else
  python3 seed_artex.py
fi
