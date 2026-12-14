#!/usr/bin/env bash
# Only aggregate output. No restore mode, DDL, temp tables, or app imports.
set -euo pipefail
mode=${1:-summary}
case "$mode" in summary|team) ;; *) echo "Usage: $0 [summary|team]" >&2; exit 2 ;; esac
docker compose exec -T app python - "$mode" < "$(dirname "$0")/audit_ag_mx_v2.py"
