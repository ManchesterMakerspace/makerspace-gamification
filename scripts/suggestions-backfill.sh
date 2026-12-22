#!/usr/bin/env bash
# Queue a refresh for every eligible member using the running worker's configuration.
set -euo pipefail

usage() {
    cat <<'HELP'
Usage: scripts/suggestions-backfill.sh [--run-id ID]

Queue checkout suggestions for all paid-up members. A new run ID is generated
when omitted. Reuse an ID to resume a run or retrieve its enrollment count.
HELP
}

case "$#" in
    0) ;;
    1)
        case "$1" in
            -h|--help) usage; exit 0 ;;
            --run-id=?*) ;;
            *) usage >&2; exit 2 ;;
        esac ;;
    2) [[ "$1" == --run-id && -n "$2" ]] || { usage >&2; exit 2; } ;;
    *) usage >&2; exit 2 ;;
esac

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "$repo_root"
# Compose handles the checkout's .env, project name and overrides.
docker compose --project-directory "$repo_root" exec -T ledger-suggestions ledger suggestions-backfill "$@"
