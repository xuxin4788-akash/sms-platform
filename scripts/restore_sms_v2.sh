#!/usr/bin/env bash
# One-off, manual only. Run from the production Compose directory.
set -euo pipefail
mode=${1:-preview}
case "$mode" in
  status|preview) ;;
  apply|undo)
    umask 077
    mkdir -p /opt/sms-platform-backup
    dump=$(mktemp "/opt/sms-platform-backup/sms-v2-$mode-XXXXXXXX.dump")
    docker compose exec -T db sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$dump"
    docker compose exec -T db pg_restore -f /dev/null < "$dump"
    echo "Backup: $dump"
    ;;
  *) echo 'Usage: bash scripts/restore_sms_v2.sh [status|preview|apply|undo]' >&2; exit 2 ;;
esac

# Stream both host files into the running container. No rebuild or app import.
dir=$(dirname "$0")
{
  cat "$dir/audit_ag_mx_v2.py" "$dir/restore_sms_v2.py" &&
    printf '\nrun_manual_recovery()\n'
} | docker compose exec -T app python - "$mode"
