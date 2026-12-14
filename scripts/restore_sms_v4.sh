#!/usr/bin/env bash
# One-off, manual only. Run from the production Compose directory.
set -euo pipefail
mode=${1:-preview}
case "$mode" in
  status|preview) ;;
  apply|undo)
    umask 077
    mkdir -p /opt/sms-platform-backup
    dump=$(mktemp "/opt/sms-platform-backup/sms-v4-$mode-XXXXXXXX.dump")
    docker compose exec -T db sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$dump"
    docker compose exec -T db pg_restore -f /dev/null < "$dump"
    echo "Backup: $dump"
    ;;
  *) echo 'Usage: bash scripts/restore_sms_v4.sh [status|preview|apply|undo]' >&2; exit 2 ;;
esac

# Use the exact host scripts even if the running app image predates them.
tar -C "$(dirname "$0")" -cf - audit_ag_mx_v2.py audit_ag_mx_v3.py restore_sms_v2.py restore_sms_v3.py audit_sms_v4.py restore_sms_v4.py |
  docker compose exec -T app python -I -c '
import sys, tarfile, types
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as src:
    for entry in src:
        name = entry.name.removesuffix(".py")
        if name not in ("audit_ag_mx_v2","audit_ag_mx_v3","restore_sms_v2","restore_sms_v3","audit_sms_v4","restore_sms_v4"):
            raise RuntimeError("Unexpected script")
        mod = sys.modules[name] = types.ModuleType(name)
        exec(compile(src.extractfile(entry).read(), entry.name, "exec"), mod.__dict__)
sys.modules["restore_sms_v4"].run(sys.argv[1])
' "$mode"
