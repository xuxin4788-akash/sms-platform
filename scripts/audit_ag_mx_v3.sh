#!/usr/bin/env bash
# Manual read-only diagnostic. No app import, migrations or recovery commands.
set -euo pipefail
dir=$(dirname "$0")
cat "$dir/audit_ag_mx_v2.py" "$dir/audit_ag_mx_v3.py" | docker compose exec -T app python - phase3
