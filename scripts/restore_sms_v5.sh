#!/usr/bin/env bash
# Manual only. Read trusted local pg_dump snapshots as data, never execute SQL.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
mode=${1:-preview}
shift || true
dir=/opt/sms-platform-backup
case "$mode" in
  preview|repair|status|undo) ;;
  *) echo "Usage: bash scripts/restore_sms_v5.sh [preview|repair|status|undo] [historical dump ...]" >&2; exit 2 ;;
esac
files=("$@")
if (( ! $# )); then
  shopt -s nullglob
  for f in "$dir"/*.{sql,sql.gz,dump,backup} /opt/sms-platform/{prod_,backup_}*.sql{,.gz}; do
    [[ -f "$f" && ! -L "$f" && "${f##*/}" != sms-v[1-5]-* ]] && files+=("$f")
  done
fi
# Pass modules in memory. No application import, rebuild or persistent copies.
bundle=$(tar -C scripts -czf - audit_ag_mx_v2.py audit_ag_mx_v3.py restore_sms_v2.py restore_sms_v3.py audit_sms_v4.py restore_sms_v4.py restore_sms_v5.py | base64 -w0)
stream_history() {
  local f
  for f in "${files[@]}"; do
    [[ -f "$f" ]] || return 1
    echo "Reading historical dump: $f" >&2
    printf 'V5_BEGIN\n'
    case "$f" in
      *.sql) cat -- "$f" || return 1 ;;
      *.sql.gz) gzip -dc -- "$f" || return 1 ;;
      *.dump|*.backup) docker compose exec -T db pg_restore --data-only -n public -t users -t sms_records -f - < "$f" || return 1 ;;
      *) echo 'Unsupported backup format' >&2; return 1 ;;
    esac
    printf '\nV5_END\n'
  done
  printf 'V5_COMPLETE\n'
}
run_phase() {
  docker compose exec -T app python -I -c '
import sys,base64,io,tarfile,types
with tarfile.open(fileobj=io.BytesIO(base64.b64decode(sys.argv[1]))) as src:
    for entry in src:
        name=entry.name.removesuffix(".py")
        mod=sys.modules[name]=types.ModuleType(name)
        exec(compile(src.extractfile(entry).read(),entry.name,"exec"),mod.__dict__)
sys.modules["restore_sms_v5"].run(sys.argv[2],sys.argv[3],sys.stdin.buffer)
' "$bundle" "$1" "${2:-}"
}
backup() {
  mkdir -p "$dir"
  local dump
  dump=$(mktemp "$dir/sms-v5-$mode-XXXXXXXX.dump")
  docker compose exec -T db sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$dump"
  docker compose exec -T db pg_restore -f /dev/null < "$dump"
  echo "Backup: $dump"
}
case "$mode" in
  status) run_phase status ;;
  undo) backup; run_phase undo; run_phase status ;;
  preview) stream_history | run_phase preview ;;
  repair)
    summary=$(stream_history | run_phase preview)
    printf '%s\n' "$summary"
    token=$(printf '%s\n' "$summary" | awk '/^PLAN_SHA256 /{print $2}')
    if [[ "$token" == NONE ]]; then echo 'No proven daily-safe transfers. No changes.'; exit 0; fi
    [[ "$token" =~ ^[0-9a-f]{64}$ ]]
    backup
    stream_history | run_phase apply "$token"
    run_phase status ;;
esac
