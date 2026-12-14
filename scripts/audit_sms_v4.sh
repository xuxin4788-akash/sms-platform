#!/usr/bin/env bash
# Only the three read-only audit modules are streamed. No deployment required.
set -euo pipefail
dir=$(dirname "$0")
cat "$dir/audit_ag_mx_v2.py" "$dir/audit_ag_mx_v3.py" "$dir/audit_sms_v4.py" |
  docker compose exec -T app python - phase4
