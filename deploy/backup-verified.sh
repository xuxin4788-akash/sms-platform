#!/usr/bin/env bash
# Restore the actual dump into a disposable, network-isolated database.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
dir="$(dirname "$PWD")/$(basename "$PWD")-backup/daily"
mkdir -p "$dir"
chmod 700 "$dir"
exec 9>"$dir/backup.lock"
flock -n 9 || exit 1
db=$(docker compose ps -q db)
image=$(docker inspect -f '{{.Image}}' "$db")
size=$(docker compose exec -T db psql -XAt -U sms_user -d sms_platform -c 'SELECT pg_database_size(current_database())')
[[ $size =~ ^[0-9]+$ ]]
# Leave headroom for the restore, its indexes and WAL on a shared host.
available=$(df -Pk "$dir" | awk 'END {print $4}')
(( available*1024 > 4*size + 1073741824 )) || { echo "备份盘空间不足，请先检查容量"; exit 1; }
tmp=$(mktemp "$dir/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX.part")
docker compose exec -T db pg_dump -U sms_user -d sms_platform -Fc > "$tmp"
file=${tmp%.part}.dump
mv "$tmp" "$file"
echo "备份已生成，等待恢复验证 $file"
check=$(docker run -d --network none --rm -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_USER=sms_user -e POSTGRES_DB=sms_platform "$image")
trap 'docker stop -t 10 "$check" >/dev/null || true' EXIT
for i in {1..60}; do
    if docker exec "$check" pg_isready -h 127.0.0.1 -U sms_user -d sms_platform >/dev/null; then break; fi
    sleep 1
done
docker exec -i "$check" pg_restore --exit-on-error --no-owner --no-acl -U sms_user -d sms_platform < "$file"
docker exec -i "$check" psql -X -U sms_user -d sms_platform -v ON_ERROR_STOP=1 <<'SQL'
BEGIN READ ONLY;
SELECT count(*) AS accounts FROM users;
SELECT count(*) AS attempts, sum(billed_segments) AS segments FROM sms_attempts;
SELECT id FROM access_history LIMIT 0;
SELECT id FROM voice_records LIMIT 0;
SELECT id FROM email_records LIMIT 0;
ROLLBACK;
SQL
# Check restored ciphertext against the running key without writing plaintext.
restored() {
    docker exec "$check" psql -XqAt -U sms_user -d sms_platform -v ON_ERROR_STOP=1 -c "$1"
}
tables=$(restored "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename IN ('staff_profiles','staff_bindings','staff_requests','staff_documents','staff_document_log')")
if [[ $tables == 0 ]]; then
    echo "旧库未安装员工档案，跳过证件核查"
else
    [[ $tables == 5 ]] || { echo "员工档案表不完整"; exit 1; }
    docs=$(restored "SELECT count(*) FROM public.staff_documents")
    [[ $docs =~ ^[0-9]+$ ]]
    if (( docs > 0 )); then
        restored "COPY (SELECT profile_id,field,ciphertext FROM public.staff_documents) TO STDOUT" |
            docker compose exec -T app python -B -m staff.crypto "$docs"
    fi
    echo "员工档案恢复核查通过，证件字段数 $docs"
fi
sha256sum "$file" > "$file.sha256"
echo "隔离恢复验证通过 $file"
